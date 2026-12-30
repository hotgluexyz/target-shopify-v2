"""TargetShopifyV2 target sink class, which handles writing streams."""


import re
import time

import backoff
import requests
from requests.exceptions import ConnectionError, ConnectTimeout, Timeout
from urllib3.exceptions import ProtocolError

from target_shopify_v2.auth import ACCESS_TOKEN_HEADER, uses_expiring_token
from target_shopify_v2.mapping import UnifiedMapping
from target_shopify_v2.s3_image import (
    cleanup_temp_images,
    get_s3_client,
    has_base64_images,
    resolve_blobs_to_urls,
)
from hotglue_singer_sdk.target_sdk.client import HotglueSink
from datetime import datetime
from hotglue_singer_sdk.exceptions import FatalAPIError, RetriableAPIError


class shopifyGraphQLV2Sink(HotglueSink):
    MAX_RETRIES = 5
    BACKOFF_FACTOR = 2
    REQUEST_TIMEOUT = (10, 60)
    # GraphQL error codes Shopify returns inside an HTTP 200 envelope that clear
    # on their own; every other code is a genuine validation or auth failure.
    RETRIABLE_GRAPHQL_CODES = ("THROTTLED", "INTERNAL_SERVER_ERROR")

    @property
    def base_url(self):
        base = self.config.get('shop')
        if not base.endswith('.myshopify.com'):
            base = f"{base}.myshopify.com"
        return f"https://{base}/admin/api/2021-07/graphql.json"

    @property
    def authenticator(self):
        """The target's ShopifyOAuthAuthenticator, shared by all sinks; None unless the token expires or is migrating."""
        if not uses_expiring_token(self.config):
            return None
        if getattr(self._target, "_shopify_authenticator", None) is None:
            authenticator_class, auth_endpoint = self._target.access_token_support(self._target)
            self._target._shopify_authenticator = authenticator_class(
                self._target, auth_endpoint=auth_endpoint
            )
        return self._target._shopify_authenticator

    def get_http_headers(self):
        headers = {}
        if self.authenticator is not None:
            headers.update(self.authenticator.auth_headers)
        else:
            # NOTE: We are defaulting to using OAuth access token first, then falling back to API Key
            headers["X-Shopify-Access-Token"] = str(
                self.config.get("access_token", self.config.get("api_key"))
            )
        headers["Content-Type"] = "application/json"
        return headers

    @staticmethod
    def _safe_to_replay(exc: Exception) -> bool:
        """True when the failure proves Shopify never executed the request."""
        if isinstance(exc, RetriableAPIError):
            # 429 is an explicit rejection; a 5xx may have committed the write.
            response = getattr(exc, "response", None)
            return response is not None and response.status_code == 429
        if isinstance(exc, ConnectTimeout):
            return True
        if isinstance(exc, ConnectionError):
            # A ProtocolError means the socket died mid-exchange, so the request
            # may have been delivered; anything else failed before transmission.
            return not isinstance(exc.args[0] if exc.args else None, ProtocolError)
        return False

    @classmethod
    def _is_transient_envelope(cls, response: requests.Response) -> bool:
        """True when an errors[] body carries a code that clears on its own."""
        try:
            errors = response.json().get("errors") or []
        except ValueError:
            return False
        return any(
            isinstance(error, dict)
            and (error.get("extensions") or {}).get("code") in cls.RETRIABLE_GRAPHQL_CODES
            for error in errors
        )

    def _validate(self, response: requests.Response, replay_safe: bool) -> None:
        """Validate the response, keeping transient GraphQL envelopes retriable.

        validate_response treats any errors[] body as fatal, but Shopify reports rate
        limiting that way inside an HTTP 200. Queries back off on those codes;
        mutations stay fatal because replaying them is not proven safe.
        """
        try:
            self.validate_response(response)
        except FatalAPIError:
            if not (replay_safe and self._is_transient_envelope(response)):
                raise
            raise RetriableAPIError(response.text, response) from None

    @backoff.on_exception(
        backoff.expo,
        (RetriableAPIError, ConnectionError, Timeout),
        max_tries=MAX_RETRIES,
        factor=BACKOFF_FACTOR,
    )
    def _post_with_retry(
        self, url: str, payload: dict, replay_safe: bool = True
    ) -> dict:
        """POST to Shopify GraphQL and return the decoded body.

        Mutations pass replay_safe=False: none of the mutations this client sends
        accept a Shopify idempotency key, so they are retried only when the failure
        proves the request never executed. Any outcome Shopify may have committed is
        raised as fatal rather than replayed into a duplicate write.
        """
        def send():
            return requests.post(
                url=url,
                json=payload,
                headers=self.get_http_headers(),
                timeout=self.REQUEST_TIMEOUT,
            )

        try:
            response = send()
            if response.status_code == 401 and self.authenticator is not None:
                # A 401 means Shopify never ran the request, so even a mutation is safe to resend
                self.authenticator.refresh_after_401(response.request.headers[ACCESS_TOKEN_HEADER])
                response = send()
            self._validate(response, replay_safe)
        except (RetriableAPIError, ConnectionError, Timeout) as exc:
            if not replay_safe and not self._safe_to_replay(exc):
                raise FatalAPIError(
                    f"Unconfirmed outcome for non-idempotent request to {url}: {exc}"
                ) from exc
            raise
        return response.json()

    def deploy_mutation(self, mutation, variables, input_name="input"):
        return self._post_with_retry(
            self.base_url,
            {"query": mutation, "variables": variables},
            replay_safe=False,
        )

    def shopify_query(self, query, variables, input_name="input"):
        self.logger.debug(f"DEBUG REQUEST- url:{self.base_url} query: {query}, variables: {variables}")
        return self._post_with_retry(
            self.base_url,
            {"query": query, "variables": variables},
        )

    def upload_order(self, record):
        mapping = UnifiedMapping()

        if "id" in record:
            return self.update_order_by_id(record)
        elif "order_number" in record:
            return self.update_order_by_number(record)
        else:
            if "order_number" not in record:
                if "customer_name" in record:
                    if record["customer_name"] is not None:
                        customer = self.query_customers(record["customer_name"])
                        if "data" in customer:
                            if customer["data"] is not None:
                                if "customers" in customer["data"]:
                                    if "edges" in customer["data"]["customers"]:
                                        if (
                                            len(customer["data"]["customers"]["edges"])
                                            > 0
                                        ):
                                            customer = customer["data"]["customers"][
                                                "edges"
                                            ][0]["node"]
                                            record["customer_id"] = customer["id"]
                                            if customer["email"]:
                                                record["email"] = customer["email"]
                payload = mapping.prepare_payload(
                    record, "sale_orders", target="shopify"
                )
                payload = self.order_lookups(payload)
                mutation = """
                        mutation draftOrderCreate($input: DraftOrderInput!) {
                        draftOrderCreate(input: $input) {
                            draftOrder {
                            id
                            }
                        }
                        }
                """
                draft_order = self.deploy_mutation(mutation, {"input": payload})
                draft_order = draft_order["data"]["draftOrderCreate"]["draftOrder"]
                # Complete the draft order
                order_status = record.get("status")
                params = {"id": draft_order["id"]}

                #1.Complete draftorder - create order
                # if status is active create order with pending payment
                if order_status in ["active"]:
                    params = {"id": draft_order["id"], "paymentPending": True}
                # if status is completed create order as completed
                elif order_status in ["completed"]:
                    params = {"id": draft_order["id"]}
                order = self.complete_draft_order(params)
                order_id = order["data"]["draftOrderComplete"]["draftOrder"]["order"]["id"]

                # DraftOrder metafields are not propagated to the resulting Order by Shopify
                order_metafields = [mapping._build_metafield(f) for f in record.get("custom_fields", [])]
                self._apply_metafields(order_id, order_metafields)

                #2. if record["fulfilled"] == true, mark order as fulfilled
                if (
                    order
                    and "order" in order["data"]["draftOrderComplete"]["draftOrder"]
                ):
                    # Check and fulfil order if there were no errors
                    self.fulfil_order(
                        record,
                        order_id,
                        payload,
                    )
                return order_id
            # Check if order is fully paid
            # self.mark_order_paid(record,res,payload)

    def update_order_by_number(self, record):
        order = self.query_order_by_name(record.get("order_number"))
        if order and order["data"]["orders"]["edges"]:
            first_order_node = order["data"]["orders"]["edges"][0]["node"]
            if first_order_node:
                order_id = first_order_node["id"]
                self.fulfil_order(record, order_id)
                return order_id
            else:
                # Handle the case where the order node is not found
                self.logger.warn(f"Unable find Order Number: {record['order_number']} for {self.stream_name}")
        else:
            # Handle the case where the order list is empty or not populated
            self.logger.warn(f"Unable find Order Number: {record['order_number']} for {self.stream_name}")

    def update_order_by_id(self, record):
        order = self.query_order(record.get("id"))
        order_id = order["data"]["order"]["id"]
        self.fulfil_order(
            record,
            order_id,
        )
        return order_id

    def fulfil_order(self, record, order_id, payload=None):
        """Create a Shopify fulfillment for a record, optionally scoped to line items.

        With no ``line_items`` on the record, every remaining item on every fulfillment
        order is fulfilled - the long-standing behavior. With ``line_items``, only those
        order line items are fulfilled, resolved to their FulfillmentOrderLineItem ids.

        Returns the new fulfillment's id, or ``None`` if the record is not fulfilled.
        """
        mutation = """
            mutation fulfillmentCreateV2($fulfillment: FulfillmentV2Input!) {
            fulfillmentCreateV2(fulfillment: $fulfillment) {
                    fulfillment {
                        # Fulfillment fields
                        id
                        trackingInfo {
                            # TrackingInfo fields
                            number
                            company
                            url
                        }
                    }
                    userErrors {
                            field
                            message
                    }
                }
            }
    """
        if not record.get("fulfilled"):
            return None

        fulfill_items = []
        if not order_id.startswith("gid://shopify/Order/"):
            order_id = "gid://shopify/Order/" + order_id

        # SalesOrders records reach this method too, and they carry the ORDER's own
        # line_items, which are not fulfillment line items. Only the Fulfillments sink
        # may scope a fulfillment.
        requested_items = record.get("line_items") if self.name == "Fulfillments" else None

        if requested_items is not None and not requested_items:
            # An empty list is ambiguous: omitting the key means "fulfill the whole
            # order", so silently treating [] the same way would over-fulfill.
            raise Exception(
                f"Fulfillment record for order {order_id} has an empty line_items "
                "list. Omit the key entirely to fulfill the whole order."
            )

        if requested_items:
            fulfill_items = self.match_fulfillment_line_items(order_id, requested_items)
        else:
            order_details = self.query_order(order_id)
            if "order" in order_details["data"]:
                fulfillment_orders = order_details["data"]["order"]["fulfillmentOrders"]["edges"]

                if not fulfillment_orders:
                    raise Exception(f"There are no fulfillment orders for this order: {order_details['data']['order']}")

                # No line items supplied: fulfill every remaining item on each fulfillment
                # order. Omitting fulfillmentOrderLineItems is what Shopify reads as "all".
                for fulfillment_order in fulfillment_orders:
                    fulfill_items.append({"fulfillmentOrderId": fulfillment_order["node"]["id"]})

        tracking_info = {
            "company": record.get("carrier"),
            "number": record.get("tracking_number"),
            "url": record.get("tracking_url"),
        }
        fulfillment_payload = {
            "lineItemsByFulfillmentOrder": fulfill_items,
            "notifyCustomer": record.get("notify_customer") is True,
            "trackingInfo": tracking_info,
        }
        res_return = self.deploy_mutation(
            mutation, {"fulfillment": fulfillment_payload}
        )
        self.post_message(res_return)
        return res_return.get('data', {}).get('fulfillmentCreateV2', {}).get('fulfillment', {}).get('id')

    @classmethod
    def build_requested_quantities(cls, requested_items):
        """Total the requested quantity per order line item, rejecting malformed entries.

        Every entry is validated: an entry with no id, or with a quantity that is not a
        positive whole number, raises rather than being skipped. Silently dropping one
        entry while fulfilling its siblings is the same class of bug this method exists
        to fix.
        """
        outstanding = {}
        for item in requested_items:
            if not isinstance(item, dict):
                raise ValueError(f"Fulfillment line item must be an object, got {item!r}")

            key = cls.normalize_line_item_id(item.get("id"))
            if not key:
                raise ValueError(f"Fulfillment line item is missing an id: {item!r}")

            outstanding[key] = outstanding.get(key, 0) + cls.validate_quantity(item.get("quantity"))

        return outstanding

    @staticmethod
    def validate_quantity(raw_quantity):
        """A requested fulfillment quantity must be a positive integer.

        Shopify types `FulfillmentOrderLineItemInput.quantity` as `Int!`, so anything
        else is invalid at the API regardless; rejecting it here fails fast with a clear
        message instead of sending a request Shopify will refuse, and avoids the silent
        truncation `int()` would do. `bool` is rejected explicitly because it subclasses
        `int` in Python.
        """
        if isinstance(raw_quantity, bool) or not isinstance(raw_quantity, int) or raw_quantity <= 0:
            raise ValueError(
                f"Fulfillment line item quantity must be a positive integer, got {raw_quantity!r}"
            )
        return raw_quantity

    @staticmethod
    def normalize_line_item_id(line_item_id):
        """Reduce a Shopify line item id to its bare numeric form.

        Shopify returns gids ("gid://shopify/LineItem/123"); callers may send either a
        gid or the bare id, so both sides are normalized before matching.
        """
        if line_item_id is None:
            return None
        return str(line_item_id).rsplit("/", 1)[-1]

    def match_fulfillment_line_items(self, order_id, requested_items):
        """Resolve requested order line items to fulfillment order line items.

        `fulfillmentOrderLineItems[].id` is the FulfillmentOrderLineItem id, not the order
        LineItem id, so the requested ids are joined through `lineItem { id }`. A fulfillment
        order holding none of the requested items is skipped entirely rather than being sent
        with a blank line item list (which Shopify would read as "fulfill everything").

        A single order line can span several fulfillment orders when Shopify splits it across
        locations, so the requested quantity is consumed across fulfillment orders in the
        order Shopify returns them, clamped to each line's remainingQuantity.
        """
        # Validate every requested entry BEFORE touching Shopify: a malformed request
        # should fail with a clear error rather than a lookup error, and should not
        # spend query capacity first.
        outstanding = self.build_requested_quantities(requested_items)

        fulfillment_orders = self.fetch_all_fulfillment_order_line_items(order_id)
        if not fulfillment_orders:
            raise Exception(f"There are no fulfillment orders for this order: {order_id}")

        fulfill_items = []
        for node in fulfillment_orders:
            entries = []
            for fulfillment_order_line_item in node.get("lineItems") or []:
                key = self.normalize_line_item_id(
                    (fulfillment_order_line_item.get("lineItem") or {}).get("id")
                )
                wanted = outstanding.get(key, 0)
                if wanted <= 0:
                    continue

                remaining = fulfillment_order_line_item.get("remainingQuantity")
                quantity = wanted if remaining is None else min(wanted, remaining)
                if quantity <= 0:
                    continue

                entries.append({"id": fulfillment_order_line_item["id"], "quantity": quantity})
                outstanding[key] = wanted - quantity

            if entries:
                fulfill_items.append({
                    "fulfillmentOrderId": node["id"],
                    "fulfillmentOrderLineItems": entries,
                })

        unmatched = sorted(key for key, quantity in outstanding.items() if quantity > 0)
        if unmatched:
            self.logger.warning(
                f"Order {order_id}: no fulfillable fulfillment order line items found for "
                f"line item(s) {unmatched}; they were not included in this fulfillment."
            )

        if not fulfill_items:
            raise Exception(
                f"None of the requested line items are fulfillable on order {order_id}: {unmatched}"
            )

        return fulfill_items

    # Page size for both fulfillment order connections. Kept modest on purpose: nested
    # connections multiply for Shopify's calculated query cost and the per-query ceiling
    # is 1000 points, so 25x25 stays well inside it. Both levels are paginated, so this
    # bounds cost per request rather than bounding how much data is retrieved.
    FULFILLMENT_ORDER_PAGE_SIZE = 25

    def fetch_all_fulfillment_order_line_items(self, order_id):
        """Every fulfillment order for an order, each with ALL of its line items.

        Both connections are paginated to exhaustion. Returns a flat list of
        ``{"id": ..., "lineItems": [ {id, remainingQuantity, lineItem: {id}}, ... ]}``.
        """
        fulfillment_orders = []
        cursor = None

        while True:
            response = self.query_fulfillment_order_line_items(order_id, after=cursor)
            order = (response.get("data") or {}).get("order")
            if not order:
                raise Exception(f"Could not load fulfillment orders for order: {order_id}")

            connection = order["fulfillmentOrders"]
            edges = connection.get("edges") or []
            for edge in edges:
                node = edge["node"]
                fulfillment_orders.append({
                    "id": node["id"],
                    "lineItems": self._all_line_items_for(node),
                })

            if not edges or not (connection.get("pageInfo") or {}).get("hasNextPage"):
                return fulfillment_orders
            cursor = edges[-1]["cursor"]

    def _all_line_items_for(self, fulfillment_order_node):
        """Drain a fulfillment order's lineItems connection, following cursors."""
        connection = fulfillment_order_node.get("lineItems") or {}
        edges = connection.get("edges") or []
        line_items = [edge["node"] for edge in edges]

        while (connection.get("pageInfo") or {}).get("hasNextPage") and edges:
            response = self.query_fulfillment_order_line_items_page(
                fulfillment_order_node["id"], edges[-1]["cursor"]
            )
            connection = ((response.get("data") or {}).get("node") or {}).get("lineItems") or {}
            edges = connection.get("edges") or []
            line_items.extend(edge["node"] for edge in edges)

        return line_items

    def query_fulfillment_order_line_items(self, order_id, after=None):
        """One page of fulfillment orders, each with its first page of line items."""
        query = """
                query($id: ID!, $first: Int!, $after: String) {
                    order(id: $id) {
                        fulfillmentOrders(first: $first, after: $after) {
                            pageInfo { hasNextPage }
                            edges {
                                cursor
                                node {
                                    id
                                    lineItems(first: $first) {
                                        pageInfo { hasNextPage }
                                        edges {
                                            cursor
                                            node {
                                                id
                                                remainingQuantity
                                                lineItem {
                                                    id
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
        """
        return self.shopify_query(
            query,
            {"id": order_id, "first": self.FULFILLMENT_ORDER_PAGE_SIZE, "after": after},
        )

    def query_fulfillment_order_line_items_page(self, fulfillment_order_id, after):
        """A further page of one fulfillment order's line items."""
        query = """
                query($id: ID!, $first: Int!, $after: String) {
                    node(id: $id) {
                        ... on FulfillmentOrder {
                            lineItems(first: $first, after: $after) {
                                pageInfo { hasNextPage }
                                edges {
                                    cursor
                                    node {
                                        id
                                        remainingQuantity
                                        lineItem {
                                            id
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
        """
        return self.shopify_query(
            query,
            {"id": fulfillment_order_id, "first": self.FULFILLMENT_ORDER_PAGE_SIZE, "after": after},
        )

    def query_sku(self, sku):
        query = """
            query tapShopify($first: Int, $query: String) {
                productVariants(first: $first, query: $query) {
                    edges {
                        cursor node {
                            id
                            product {
                                id
                            }
                        }
                    },
                pageInfo { hasNextPage }
                }
            }
        """
        return self.shopify_query(query, {"first": 1, "query": f"sku:{sku}"})

    def query_order(self, order_id):
        query = """
                query($id:ID!){
                    order(id: $id) {
                        name
                        id
                        lineItems(first:10){
                            edges{
                                node{
                                    id
                                    name
                                    quantity
                                    requiresShipping
                                }
                            }
                        }
                        fulfillments(first:50){
                            id
                            trackingInfo{
                                number
                                company

                            }
                        }
                        fulfillmentOrders(first:100){
                            edges{
                                node{
                                    id
                                }
                            }
                        }
                    }
                }
        """
        return self.shopify_query(query, {"id": order_id})
    
    def complete_draft_order(self, params):
        #completes a draft order to create an order
        res_return = {}
        #create order with pending payment
        if params.get("paymentPending"):
            mutation = """ 
                mutation draftOrderComplete($id: ID!, $paymentPending: Boolean) {
                    draftOrderComplete(id: $id, paymentPending: $paymentPending) {
                        draftOrder {
                        id
                        order {
                            id
                        }
                        }
                        userErrors {
                            field
                            message
                        }
                    }
                }
            """
        else:
        #create order as completed
            mutation = """ 
                mutation draftOrderComplete($id: ID!) {
                    draftOrderComplete(id: $id) {
                        draftOrder {
                            id
                        order {
                            id
                        }
                        }
                        userErrors {
                                field
                                message
                            }
                    }
                }
            """
        res_return = self.deploy_mutation(mutation, params)
        self.post_message(res_return)
        return res_return

    def mark_order_paid(self, record, res, payload=None):
        mutation = """
                mutation draftOrderComplete($input: OrderMarkAsPaidInput!) {
                    orderMarkAsPaid(input: $input) {
                        	order {
                                id
                            }

                    }
                }
        """
        if "delivery_status" in record:
            if record["delivery_status"] == "delivered":
                res = self.deploy_mutation(mutation, {"input": {"id": res["id"]}})
                self.post_message(res)

    def _wait_for_media_ready(self, product_id: str, expected_count: int, max_wait: int = 300):
        """Poll all product media until at least `expected_count` items exist and all are terminal (READY or FAILED)."""
        query = """
            query($id: ID!) {
              product(id: $id) {
                media(first: 250) {
                  edges { node { status } }
                }
              }
            }
        """
        terminal = {"READY", "FAILED"}
        deadline = time.time() + max_wait
        while time.time() < deadline:
            res = self.shopify_query(query, {"id": product_id})
            product = (res.get("data") or {}).get("product") or {}
            nodes = (product.get("media") or {}).get("edges") or []
            statuses = [n["node"]["status"] for n in nodes]
            if len(statuses) >= expected_count and all(s in terminal for s in statuses):
                return
            time.sleep(3)
        self.logger.warning(
            f"Media processing did not complete within {max_wait}s for {product_id}. "
            "Proceeding with S3 cleanup; Shopify should have fetched the image by now."
        )

    def _split_variants(self, variants):
        """Partition variants into (to_update, to_create) based on presence of id."""
        to_update = [v for v in variants if "id" in v]
        to_create = [v for v in variants if "id" not in v]
        return to_update, to_create

    def _bulk_update_variants(self, product_id, variants):
        if not variants:
            return None
        for v in variants:
            v.pop("title", None)
        mutation = """
            mutation productVariantsBulkUpdate($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
            productVariantsBulkUpdate(productId: $productId, variants: $variants) {
                product { id }
                productVariants { id }
                userErrors { field message }
            }
            }"""
        res = self.deploy_mutation(mutation, {"productId": product_id, "variants": variants})
        self.post_message(res)
        return res

    def _bulk_create_variants(self, product_id, variants, remove_standalone=False):
        if not variants:
            return None
        for v in variants:
            title = v.pop("title", None)
            if title and "optionValues" not in v:
                v["optionValues"] = [{"optionName": "Title", "name": title}]
        strategy = ", strategy: REMOVE_STANDALONE_VARIANT" if remove_standalone else ""
        mutation = f"""
            mutation productVariantsBulkCreate($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {{
            productVariantsBulkCreate(productId: $productId{strategy}, variants: $variants) {{
                product {{ id }}
                productVariants {{ id }}
                userErrors {{ field message }}
            }}
            }}"""
        res = self.deploy_mutation(mutation, {"productId": product_id, "variants": variants})
        self.post_message(res)
        return res

    def upload_product(self, record):
        mapping = UnifiedMapping()
        location = None
        locations = self.query_locations(None)

        record["variants"] = record.get("variants") or []

        uploaded_keys = []
        s3_client = None

        try:
            # Upload base64 blobs from image_blobs to S3 and merge the resulting pre-signed URLs into image_urls
            s3_client = get_s3_client(self.config) if has_base64_images(record) else None
            if s3_client:
                if record.get("image_blobs"):
                    resolved = resolve_blobs_to_urls(record.pop("image_blobs"), s3_client, self.config, uploaded_keys)
                    record["image_urls"] = list(record.get("image_urls") or []) + resolved
                for variant in record["variants"]:
                    if variant.get("image_blobs"):
                        resolved = resolve_blobs_to_urls(variant.pop("image_blobs"), s3_client, self.config, uploaded_keys)
                        variant["image_urls"] = list(variant.get("image_urls") or []) + resolved

            product_id = record.get("id")
            for variant in record["variants"]:
                sku = variant.get("sku")
                if sku:
                    ids = self.query_sku(sku)
                    try:
                        ids = ids["data"]["productVariants"]["edges"]
                    except KeyError:
                        ids = None
                    if ids:
                        ids = ids[0]["node"]
                        variant["id"] = ids["id"]
                        product_id = ids["product"]["id"]
            record["id"] = product_id

            if "data" in locations:
                if len(locations["data"]["locations"]["edges"]) > 0:
                    locations = locations["data"]["locations"]["edges"]
                    valid_locations = [
                        loc["node"] for loc in locations if loc["node"]["isActive"]
                    ]
                    if len(valid_locations) == 1:
                        location = valid_locations[0]

                    elif "location" in record:
                        if "name" in record["location"]:
                            location = next(
                                (
                                    loc
                                    for loc in valid_locations
                                    if loc["name"] == record["location"]["name"]
                                ),
                                None,
                            )
            if location:
                record["location"] = dict(id=location["id"], name=location["name"])
            else:
                raise NameError("Missing location")

            payload = mapping.prepare_payload(record, "products", target="shopify")

            # images is not accepted in ProductInput; pass as top-level media argument instead
            raw_images = payload.pop("images", None) or []
            media = [{"originalSource": img["src"], "mediaContentType": "IMAGE"} for img in raw_images if img.get("src")]

            # fix the id if missing prefix
            if payload.get("id"):
                if "gid://shopify/Product/" not in payload["id"]:
                    payload["id"] = "gid://shopify/Product/" + str(payload["id"])

                product_id = payload["id"]
                variants_update, variants_create = self._split_variants(payload.pop("variants", []))

                mutation = """
                    mutation productUpdate($input: ProductInput!, $media: [CreateMediaInput!]!) {
                    productUpdate(input: $input, media: $media) {
                        product { id }
                    }
                    }"""
                res = self.deploy_mutation(mutation, {"input": payload, "media": media})
                self.post_message(res)
                if media:
                    self._wait_for_media_ready(product_id, expected_count=len(media))
                self._bulk_update_variants(product_id, variants_update)
                self._bulk_create_variants(product_id, variants_create)
            else:
                variants_create = payload.pop("variants", [])
                for v in variants_create:
                    v.pop("id", None)

                mutation = """
                    mutation productCreate($input: ProductInput!, $media: [CreateMediaInput!]!) {
                    productCreate(input: $input, media: $media) {
                        product { id }
                    }
                    }"""
                res = self.deploy_mutation(mutation, {"input": payload, "media": media})
                self.post_message(res)
                product_id = res["data"]["productCreate"]["product"]["id"]
                if media:
                    self._wait_for_media_ready(product_id, expected_count=len(media))
                self._bulk_create_variants(product_id, variants_create, remove_standalone=True)
            return product_id
        finally:
            if s3_client and uploaded_keys:
                cleanup_temp_images(s3_client, uploaded_keys)

    def order_lookups(self, payload):
        lineitems = payload["lineItems"]
        new_lineItems = []
        for lineitem in lineitems:
            new_item = lineitem
            if "id" not in lineitem:
                if "sku" in lineitem:
                    item = self.query_variants(f"sku:{lineitem['sku']}")
                elif "title" in lineitem:
                    item = self.query_variants(f"title:{lineitem['title']}")
                if "edges" in item["data"]["productVariants"]:
                    if len(item["data"]["productVariants"]["edges"]) > 0:
                        item = item["data"]["productVariants"]["edges"][0]["node"]
                        new_item.update(
                            {
                                "variantId": item["id"],
                                "sku": item["sku"],
                                "title": item["title"],
                            }
                        )
            new_lineItems.append(new_item)
        payload["lineItems"] = new_lineItems
        return payload

    def query_customers(self, filter):
        query = """
                query($filter:String){
                customers(first: 10, query: $filter) {
                    edges {
                    node {
                        id
                        displayName
                        email
                    }
                }
                }
                }
        """
        return self.shopify_query(query, {"filter": filter})

    def query_order_by_name(self, filter):
        query = """
               query($filter:String){
                orders(first: 10, query: $filter) {
                    edges {
                    node {
                        id
                    }
                }
                }
                }
        """
        return self.shopify_query(query, {"filter": filter})

    def query_variants(self, filter):
        query = """
                query($filter:String){
                productVariants(first: 10, query: $filter) {
                    edges {
                    node {
                        id
                        sku
                        title
                    }
                }
                }
                }
        """
        return self.shopify_query(query, {"filter": filter})

    def query_locations(self, filter):
        query = """
                query($filter:String){
                locations(first: 25, query: $filter) {
                    edges {
                    node {
                        id
                        name
                        isActive
                    }
                }
                }
                }
        """
        return self.shopify_query(query, {"filter": filter})

    def query_products(self, filter):
        if "variant_id" in filter:
            query = """
                query tapShopify($id: ID!) {
                    productVariant(id: $id) {
                        id
                        product {
                            id
                        }
                        inventoryItem{
                            id
                            sku
                            inventoryLevels(first:25){
                                edges{
                                    node{
                                        id
                                        quantities(names: ["available"]) {
                                            name
                                            quantity
                                        }
                                        location {
                                            id
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            """
            return self.shopify_query(
                query,
                {"id": "gid://shopify/ProductVariant/" + re.findall("\d+", filter)[0]},
            )
        else:
            query = """
                query($filter:String){
                    products(first: 10, query: $filter) {
                        edges {
                        node {
                            id
                            title
                            totalInventory
                            tracksInventory
                            variants(first: 10){
                                edges{
                                    node{
                                        id
                                        inventoryItem{
                                            id
                                            sku
                                            inventoryLevels(first:25){
                                                edges{
                                                    node{
                                                        id
                                                        quantities(names: ["available"]) {
                                                            name
                                                            quantity
                                                        }
                                                        location {
                                                            id
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            }

                        }
                    }
                }
                }
            """
            return self.shopify_query(query, {"filter": filter})

    def get_product_filter_key(self, item):
        if len(item.get("variant_id", [])) > 0:
            return {"key": "variant_id", "val": eval(item["variant_id"])}
        if len(item["sku"]) > 0:
            return {"key": "sku", "val": item["sku"]}
        elif len(item["product_name"]) > 0:
            return {"key": "title", "val": item["product_name"]}

    def get_inventory_levels(self, detail):
        if "errors" in detail:
            return None

        inventories = []
        inventory_item = []

        # Gets inventory items
        if detail["data"].get("productVariant"):
            inv = detail["data"]["productVariant"].get("inventoryItem")
            if inv:
                inventory_item.append(inv)

        elif detail["data"].get("products") and len(detail["data"]["products"]["edges"]) > 0:
            for product in detail["data"]["products"]["edges"]:
                for variant in product["node"]["variants"]["edges"]:
                    if variant["node"]["inventoryItem"]:
                        inventory_item.append(variant["node"]["inventoryItem"])

        if len(inventory_item) == 0:
            return None

        for item in inventory_item:
            inventory_item_id = item.get("id")
            for level in item["inventoryLevels"]["edges"]:
                node = level.get("node", {})
                quantities = node.get("quantities", [])
                available = quantities[0].get("quantity", 0) if quantities else 0
                inventories.append(
                    {
                        "inventory_id": node.get("id"),
                        "inventory_item_id": inventory_item_id,
                        "available": available,
                        "location_id": node.get("location", {}).get("id"),
                    }
                )

        return inventories

    def update_product_mutation(
        self, location_id, inventory_item_id, quantity, update_field="delta"
    ):
        mutation = """
            mutation inventoryAdjustQuantities($input: InventoryAdjustQuantitiesInput!) {
              inventoryAdjustQuantities(input: $input) {
                userErrors {
                  field
                  message
                }
                inventoryAdjustmentGroup {
                  createdAt
                  reason
                  changes {
                    name
                    delta
                  }
                }
              }
            }
        """
        res = self.deploy_mutation(
            mutation,
            {
                "input": {
                    "name": "available",
                    "reason": "correction",
                    "changes": [
                        {
                            "locationId": location_id,
                            "inventoryItemId": inventory_item_id,
                            update_field: quantity,
                        }
                    ],
                }
            },
        )
        self.post_message(res)
        return res

    def update_inventory(self, item):
        operation = "add"
        filter_key = self.get_product_filter_key(item)
        products = self.query_products(f"{filter_key['key']}:{filter_key['val']}")
        inventories = self.get_inventory_levels(products)
        quantity = None

        if not inventories:
            raise Exception(f"Inventory lookup failed: no inventory levels found for query '{filter_key['key']}:{filter_key['val']}'")

        if "operation" not in item:
            return None

        operation = item["operation"]

        location_id = item.get("location_id")
        if location_id:
            if not str(location_id).startswith("gid://shopify/Location/"):
                location_id = "gid://shopify/Location/" + str(location_id)
            matched = [inv for inv in inventories if inv["location_id"] == location_id]
            if not matched:
                raise Exception(f"No inventory found for location_id '{location_id}'")
            inventories = matched

        for inventory in inventories:
            if operation == "subtract":
                quantity = int(f"-{item['quantity']}")

            elif operation == "add":
                quantity = int(item["quantity"])

            elif operation == "set":
                # We need to calculate the delta between the current quantity and the desired quantity
                # as the mutation only works adding or subtracting from the current quantity
                quantity = int(item["quantity"])
                available_quantity = inventory["available"]
                quantity = quantity - available_quantity
            else:
                raise Exception("Unrecognized operation for inventory Update")

            if quantity is None:
                raise Exception("No quantity set for inventory Update")

            self.logger.info("Updating inventory for Inventory ID {}".format(inventory["inventory_id"]))
            self.update_product_mutation(
                inventory["location_id"], inventory["inventory_item_id"], quantity
            )
        return inventories[0]["inventory_item_id"]

    def delete_product(self, record):
        product_id = record.get("id")

        if not product_id:
            raise ValueError("Cannot delete product: no 'id' resolved on record")

        if "gid://shopify/Product/" not in str(product_id):
            product_id = f"gid://shopify/Product/{product_id}"

        mutation = """
            mutation productDelete($input: ProductDeleteInput!) {
              productDelete(input: $input) {
                deletedProductId
                userErrors {
                  message
                }
              }
            }"""

        res = self.deploy_mutation(mutation, {"input": {"id": product_id}})
        self.post_message(res, parse_messages_in_error=True)
        deleted_id = (res.get("data") or {}).get("productDelete", {}).get("deletedProductId")

        if not deleted_id:
            raise Exception(f"productDelete did not return deletedProductId: {res}")

        return deleted_id

    def _apply_metafields(self, owner_id: str, metafields: list) -> None:
        """Set metafields on an owner resource via metafieldsSet (sent in batches of 25)."""
        if not metafields:
            return
        mutation = """
            mutation metafieldsSet($metafields: [MetafieldsSetInput!]!) {
              metafieldsSet(metafields: $metafields) {
                metafields { id key namespace ownerType }
                userErrors { field message }
              }
            }
        """
        inputs = [
            {
                "ownerId": owner_id,
                "namespace": mf.get("namespace", "custom"),
                "key": mf["key"],
                "type": mf.get("type", "single_line_text_field"),
                "value": str(mf["value"]),
            }
            for mf in metafields
        ]
        for i in range(0, len(inputs), 25):
            res = self.deploy_mutation(mutation, {"metafields": inputs[i:i + 25]})
            self.post_message(res, parse_messages_in_error=True)

    def post_message(self, res, parse_messages_in_error=False):

        if "errors" in res:
            self.update_state({"error_response": res["errors"]})
            raise Exception(res["errors"])
        
        data = res.get("data", {})
        for key in data:
            if data[key].get("userErrors"):
                if parse_messages_in_error:
                    messages = [e.get("message") for e in data[key]["userErrors"] if e.get("message")]
                    if messages:
                        raise Exception("; ".join(messages))
                raise Exception(data[key]["userErrors"])


    def preprocess_record(self, record: dict, context: dict) -> dict:
        for key, value in record.items():
            if isinstance(value, datetime):
                record[key] = value.strftime("%Y-%m-%dT%H:%M:%SZ")
        return record
    
    def validate_response(self, response: requests.Response) -> None:
        """Validate HTTP response."""
        if response.json().get("errors"):
            raise FatalAPIError(response.text)
        if response.status_code in [429] or 500 <= response.status_code < 600:
            msg = self.response_error_message(response)
            raise RetriableAPIError(msg, response)
        elif 400 <= response.status_code < 500:
            try:
                msg = response.text
            except:
                msg = self.response_error_message(response)
            raise FatalAPIError(msg)
