"""
Trading tools for Polymarket MCP server.
Implements 12 comprehensive tools for order management and smart trading.
"""
import logging
import math
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from typing import Any, Dict, List, Optional, Tuple

import mcp.types as types

from ..auth import PolymarketClient
from ..config import PolymarketConfig
from ..utils import (
    EndpointCategory,
    MarketData,
    OrderRequest,
    Position,
    SafetyLimits,
    get_rate_limiter,
    rate_limit_note,
)

logger = logging.getLogger(__name__)

VALID_ORDER_TYPES: List[str] = ["GTC", "GTD", "FOK", "FAK"]

# Declarative bounds for limit orders, single-sourced here: the
# create_limit_order schema and the create_batch_orders item schema both
# reference these constants so the public contract cannot drift from itself
# (T-0451). The runtime validator (SafetyLimits.validate_order) keeps
# enforcing the same values per item.
LIMIT_PRICE_MIN = 0.01
LIMIT_PRICE_MAX = 0.99
ORDER_SIZE_MIN = 1

def _parse_utc_timestamp(raw: Any, *, is_end_bound: bool = False) -> datetime:
    """Normalize ISO-8601 strings (aware, naive, or Z-suffixed) and Unix epochs to UTC."""
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        ts = float(raw)
        if abs(ts) > 1e11:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=timezone.utc)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise ValueError("Empty timestamp")
        if text.isdigit():
            ts = float(int(text))
            if abs(ts) > 1e11:
                ts /= 1000.0
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        is_date_only = len(text) == 10 and "T" not in text and " " not in text
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if is_end_bound and is_date_only:
            dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    raise TypeError(f"Unsupported timestamp value: {raw!r}")


async def _note_clob_429(rate_limiter: Any, exc: BaseException) -> None:
    """Thin delegate to the shared 429 note helper; the order-placement
    wiring pins ``EndpointCategory.TRADING_BURST`` (arming a different
    category would delay the wrong tool's backoff). The Retry-After clamp
    lives in ``handle_429_error``.
    """
    await rate_limit_note.note_clob_429(
        rate_limiter, exc, EndpointCategory.TRADING_BURST
    )




def resolve_token_id(
    market: Dict[str, Any],
    outcome: Optional[str],
    market_id: str
) -> Tuple[str, str]:
    """
    Resolve which outcome token an order targets.

    Args:
        market: Market payload from the CLOB API (must contain 'tokens')
        outcome: Desired outcome label, e.g. 'Yes', 'No', 'Lakers'. When None,
            only Yes/No markets can be resolved, and 'Yes' is used.
        market_id: Market condition ID, for error messages

    Returns:
        Tuple of (token_id, outcome_label)

    Raises:
        ValueError: If the market has no tokens, the outcome does not exist,
            or no outcome was given for a market that is not Yes/No.
    """
    tokens = market.get('tokens') or []
    if not tokens:
        raise ValueError(f"No tokens found for market {market_id}")

    labels = [str(token.get('outcome') or '').strip() for token in tokens]

    if outcome is not None:
        wanted = str(outcome).strip().casefold()
        matches = [i for i, label in enumerate(labels) if label.casefold() == wanted]
        if len(matches) == 1:
            index = matches[0]
            return tokens[index]['token_id'], labels[index]
        if not matches:
            raise ValueError(
                f"Outcome '{outcome}' not found in market {market_id}. "
                f"Available outcomes: {labels}"
            )
        raise ValueError(
            f"Outcome '{outcome}' matches multiple tokens in market {market_id}: {labels}"
        )

    # Without an explicit outcome, only a Yes/No market can be resolved safely.
    # Guessing on a sports or multi-outcome market would trade the wrong side.
    yes_matches = [i for i, label in enumerate(labels) if label.casefold() == 'yes']
    if len(yes_matches) == 1:
        index = yes_matches[0]
        return tokens[index]['token_id'], labels[index]

    raise ValueError(
        f"Market {market_id} is not a Yes/No market, so the outcome cannot be "
        f"inferred. Pass 'outcome' explicitly. Available outcomes: {labels}"
    )


def parse_tick_size(tick_raw: Any) -> Optional[Decimal]:
    """
    Decode an orderbook's tick_size wire value into a Decimal.

    Args:
        tick_raw: The tick_size field as delivered by the wire (a string on
            the live OrderBookSummary payload; absent on stubbed books).

    Returns:
        The tick as a Decimal, or None when the field is absent or unusable
        (non-numeric / non-positive / non-finite - NaN raises on comparison
        and Infinity has no meaningful tick). Callers keep the legacy
        no-alignment behavior in the None case.

    Note:
        Decimal construction happens from the STRING form of the value -
        arithmetic in float would re-introduce the silent drift this module
        guards against (e.g. 0.40 + 0.10 * 0.1 = 0.40999999999999998).
    """
    if tick_raw is None:
        return None
    try:
        tick = Decimal(str(tick_raw))
        # The comparison and the finiteness check live INSIDE the try: a NaN
        # tick raises InvalidOperation on comparison (trapped), and +/-inf
        # passes the "> 0" test - both are unusable per the docstring, so
        # they decode to None (legacy no-alignment behavior), never as a
        # cryptic error envelope from the tools.
        if tick <= 0:
            return None
        if not tick.is_finite():
            return None
    except (TypeError, ValueError, ArithmeticError):
        return None
    return tick


async def _note_clob_429_cat(
    rate_limiter: Any,
    exc: BaseException,
    category: Any,
) -> None:
    """Thin delegate to the shared 429 note helper; ``category`` passes
    through verbatim to match the acquire() that preceded the failing
    call. The Retry-After clamp lives in ``handle_429_error``.
    """
    await rate_limit_note.note_clob_429(rate_limiter, exc, category)


class TradingTools:
    """
    Trading tools for Polymarket.

    Provides 12 tools organized into three categories:
    - Order Creation (4 tools)
    - Order Management (6 tools)
    - Smart Trading (2 tools)
    """

    def __init__(
        self,
        client: PolymarketClient,
        safety_limits: SafetyLimits,
        config: PolymarketConfig
    ):
        self.client = client
        self.safety_limits = safety_limits
        self.config = config
        self.rate_limiter = get_rate_limiter()

    # ========== ORDER CREATION TOOLS ==========

    async def create_limit_order(
        self,
        market_id: str,
        side: str,
        price: float,
        size: float,
        order_type: str = "GTC",
        expiration: Optional[int] = None,
        outcome: Optional[str] = None,
        confirm: bool = False
    ) -> Dict[str, Any]:
        """
        Create a limit order on Polymarket.

        Args:
            market_id: Market condition ID
            side: 'BUY' or 'SELL'
            price: Limit price (0.00-1.00)
            size: Order size in USD
            order_type: 'GTC'|'GTD'|'FOK'|'FAK' (default 'GTC')
            expiration: Unix timestamp for GTD orders (optional)
            outcome: Outcome to trade, e.g. 'Yes', 'No', 'Lakers'. Required for
                markets that are not Yes/No.
            confirm: Set True to place an order that needs confirmation. Without
                it, such an order is reported back instead of being placed.

        Returns:
            Dict with order ID, status, and details

        Raises:
            ValueError: If safety checks fail or invalid parameters
        """
        try:
            # Rate limit check
            await self.rate_limiter.acquire(EndpointCategory.TRADING_BURST)

            # Validate parameters
            if not 0 < price <= 1.0:
                raise ValueError(f"Price must be between 0 and 1, got {price}")

            if not (isinstance(size, (int, float)) and math.isfinite(size)):
                raise ValueError(f"Size must be a positive finite number, got {size}")
            if size <= 0:
                raise ValueError(f"Size must be positive, got {size}")

            side = side.upper()
            if side not in ['BUY', 'SELL']:
                raise ValueError(f"Side must be BUY or SELL, got {side}")

            order_type = order_type.upper()
            if order_type not in VALID_ORDER_TYPES:
                raise ValueError(f"Invalid order type: {order_type}")

            if order_type == 'GTD' and not expiration:
                raise ValueError("GTD orders require expiration timestamp")

            # Get market data
            logger.info(f"Fetching market data for {market_id}")
            market = await self.client.get_market(market_id)

            token_id, outcome_label = resolve_token_id(market, outcome, market_id)

            # Get orderbook for validation
            orderbook = await self.client.get_orderbook(token_id)

            # Parse orderbook data
            bids = orderbook.get('bids', [])
            asks = orderbook.get('asks', [])

            best_bid = float(bids[0]['price']) if bids else 0.0
            best_ask = float(asks[0]['price']) if asks else 1.0

            # Tick validation (fail-loud): the exchange client rejects prices
            # outside [tick, 1-tick] (py_clob_client price_valid) and the
            # order builder SILENTLY rounds unaligned prices (round_normal) -
            # a different order than the one requested. Both are rejected
            # here, before anything posts. The RANGE check runs first: an
            # out-of-range price reports the range (matching the client's own
            # error, e.g. 0.995 on a 0.01-tick market), and alignment then
            # only fires for in-range prices, so its two suggested neighbors
            # are always themselves valid prices.
            tick_raw = orderbook.get('tick_size')
            tick = parse_tick_size(tick_raw)
            if tick is not None:
                price_d = Decimal(str(price))
                if not (tick <= price_d <= 1 - tick):
                    raise ValueError(
                        f"Price {price} outside the valid range "
                        f"[{tick}, {1 - float(tick)}] "
                        f"for tick size {tick_raw}"
                    )
                if price_d % tick != 0:
                    floor_price = (price_d / tick).to_integral_value(
                        rounding=ROUND_FLOOR
                    ) * tick
                    ceil_price = (price_d / tick).to_integral_value(
                        rounding=ROUND_CEILING
                    ) * tick
                    raise ValueError(
                        f"Price {price} is not aligned to the market's tick "
                        f"size {tick_raw}. Nearest valid prices: "
                        f"{float(floor_price)} or {float(ceil_price)}"
                    )

            # Calculate liquidity
            bid_liquidity = sum(float(b['price']) * float(b['size']) for b in bids[:10])
            ask_liquidity = sum(float(a['price']) * float(a['size']) for a in asks[:10])

            market_data = MarketData(
                market_id=market_id,
                token_id=token_id,
                best_bid=best_bid,
                best_ask=best_ask,
                bid_liquidity=bid_liquidity,
                ask_liquidity=ask_liquidity,
                total_volume=float(market.get('volume', 0))
            )

            # Get current positions
            positions_data = await self.client.get_positions()
            positions = self._convert_positions(positions_data)

            # Convert size from USD to shares
            size_in_shares = size / price

            # Create order request for validation
            order_request = OrderRequest(
                token_id=token_id,
                price=price,
                size=size_in_shares,
                side=side,
                market_id=market_id
            )

            # Safety validation
            is_valid, error_msg = self.safety_limits.validate_order(
                order_request,
                positions,
                market_data
            )

            if not is_valid:
                raise ValueError(f"Safety check failed: {error_msg}")

            # Confirmation gate. This must block the order, not just log it:
            # the caller has to come back with confirm=True.
            if self.safety_limits.should_require_confirmation(
                order_request,
                self.config.ENABLE_AUTONOMOUS_TRADING
            ) and not confirm:
                if self.config.ENABLE_AUTONOMOUS_TRADING:
                    reason = (
                        f"order value ${size:.2f} exceeds the confirmation threshold "
                        f"of ${self.config.REQUIRE_CONFIRMATION_ABOVE_USD:.2f}"
                    )
                else:
                    reason = "autonomous trading is disabled (ENABLE_AUTONOMOUS_TRADING=false)"

                logger.warning(f"Order NOT placed - confirmation required: {reason}")
                return {
                    "success": False,
                    "status": "confirmation_required",
                    "reason": reason,
                    "message": (
                        "Review the details and call again with confirm=true to place "
                        "this order."
                    ),
                    "details": {
                        "market_id": market_id,
                        "token_id": token_id,
                        "outcome": outcome_label,
                        "side": side,
                        "price": price,
                        "size_shares": size_in_shares,
                        "size_usd": size,
                        "order_type": order_type,
                    }
                }

            # Post order
            logger.info(
                f"Posting limit order: {side} {size_in_shares:.2f} shares @ {price} "
                f"({order_type})"
            )

            order_response = await self.client.post_order(
                token_id=token_id,
                price=price,
                size=size_in_shares,
                side=side,
                order_type=order_type,
                expiration=expiration
            )

            result = {
                "success": True,
                "order_id": order_response.get('orderID'),
                "status": order_response.get('status', 'submitted'),
                "details": {
                    "market_id": market_id,
                    "token_id": token_id,
                    "outcome": outcome_label,
                    "side": side,
                    "price": price,
                    "size_shares": size_in_shares,
                    "size_usd": size,
                    "order_type": order_type,
                    "timestamp": datetime.now(timezone.utc).isoformat()
                },
                "order_response": order_response
            }

            logger.info(f"Order created successfully: {result['order_id']}")
            return result

        except Exception as e:
            await _note_clob_429(self.rate_limiter, e)
            logger.error(f"Failed to create limit order: {e}")
            return {
                "success": False,
                "error": str(e),
                "details": {
                    "market_id": market_id,
                    "side": side,
                    "price": price,
                    "size_usd": size
                }
            }

    async def create_market_order(
        self,
        market_id: str,
        side: str,
        size: float,
        outcome: Optional[str] = None,
        confirm: bool = False
    ) -> Dict[str, Any]:
        """
        Execute market order at best available price (FOK).

        Args:
            market_id: Market condition ID
            side: 'BUY' or 'SELL'
            size: Order size in USD
            outcome: Outcome to trade, e.g. 'Yes', 'No', 'Lakers'. Required for
                markets that are not Yes/No.

        Returns:
            Dict with execution details
        """
        try:
            # Get current best price
            market = await self.client.get_market(market_id)
            token_id, outcome_label = resolve_token_id(market, outcome, market_id)

            # Get best price from orderbook
            orderbook = await self.client.get_orderbook(token_id)

            side_upper = side.upper()
            if side_upper == 'BUY':
                # Buy at best ask
                asks = orderbook.get('asks', [])
                if not asks:
                    raise ValueError("No asks available in orderbook")
                best_price = float(asks[0]['price'])
            else:
                # Sell at best bid
                bids = orderbook.get('bids', [])
                if not bids:
                    raise ValueError("No bids available in orderbook")
                best_price = float(bids[0]['price'])

            logger.info(
                f"Executing market order: {side} ${size} @ market price {best_price}"
            )

            # Use FOK (Fill-Or-Kill) for market orders. Pass the resolved outcome
            # so the same token is traded, not re-inferred.
            result = await self.create_limit_order(
                market_id=market_id,
                side=side,
                price=best_price,
                size=size,
                order_type='FOK',
                outcome=outcome_label,
                confirm=confirm
            )

            result['execution_type'] = 'market_order'
            result['executed_price'] = best_price

            return result

        except Exception as e:
            await _note_clob_429(self.rate_limiter, e)
            logger.error(f"Failed to create market order: {e}")
            return {
                "success": False,
                "error": str(e),
                "execution_type": "market_order",
                "details": {
                    "market_id": market_id,
                    "side": side,
                    "size_usd": size
                }
            }

    async def create_batch_orders(
        self,
        orders: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """
        Submit multiple orders in batch.

        Args:
            orders: List of order objects with fields:
                - market_id (str)
                - side (str)
                - price (float)
                - size (float)
                - order_type (str, optional)
                - expiration (int, optional)

        Returns:
            Dict with results for each order
        """
        try:
            await self.rate_limiter.acquire(EndpointCategory.BATCH_OPS)

            results = []
            successful = 0
            failed = 0
            awaiting_confirmation = 0

            logger.info(f"Processing batch of {len(orders)} orders")

            # Process orders sequentially (could be parallelized with care)
            for idx, order in enumerate(orders):
                try:
                    result = await self.create_limit_order(
                        market_id=order['market_id'],
                        side=order['side'],
                        price=order['price'],
                        size=order['size'],
                        order_type=order.get('order_type', 'GTC'),
                        expiration=order.get('expiration'),
                        outcome=order.get('outcome'),
                        confirm=order.get('confirm', False)
                    )

                    entry = {
                        "index": idx,
                        "success": result.get('success', False),
                        "order_id": result.get('order_id'),
                        "details": result.get('details', {})
                    }
                    # A gated order has not failed - it is waiting on confirm=true.
                    if result.get('status') == 'confirmation_required':
                        entry["status"] = "confirmation_required"
                        entry["reason"] = result.get('reason')
                        awaiting_confirmation += 1
                    elif result.get('success'):
                        successful += 1
                    else:
                        failed += 1

                    results.append(entry)

                except Exception as e:
                    logger.error(f"Order {idx} failed: {e}")
                    results.append({
                        "index": idx,
                        "success": False,
                        "error": str(e),
                        "details": order
                    })
                    failed += 1

            batch_result = {
                "success": successful > 0,
                "total_orders": len(orders),
                "successful": successful,
                "awaiting_confirmation": awaiting_confirmation,
                "failed": failed,
                "results": results
            }

            if awaiting_confirmation and not successful:
                batch_result["status"] = "confirmation_required"
                batch_result["message"] = (
                    f"No order was placed: {awaiting_confirmation} of {len(orders)} "
                    "require confirmation. Re-send them with confirm=true."
                )

            return batch_result

        except Exception as e:
            logger.error(f"Batch order processing failed: {e}")
            return {
                "success": False,
                "error": str(e),
                "total_orders": len(orders)
            }

    async def suggest_order_price(
        self,
        market_id: str,
        side: str,
        size: float,
        strategy: str = 'mid',
        outcome: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        AI suggests optimal price for order.

        Args:
            market_id: Market condition ID
            side: 'BUY' or 'SELL'
            size: Order size in USD
            strategy: 'aggressive'|'passive'|'mid'
            outcome: Outcome to price, e.g. 'Yes', 'No', 'Lakers'. Required for
                markets that are not Yes/No.

        Returns:
            Dict with suggested price and reasoning
        """
        try:
            await self.rate_limiter.acquire(EndpointCategory.MARKET_DATA)

            # Get market data
            market = await self.client.get_market(market_id)
            token_id, outcome_label = resolve_token_id(market, outcome, market_id)
            orderbook = await self.client.get_orderbook(token_id)

            # Parse orderbook
            bids = orderbook.get('bids', [])
            asks = orderbook.get('asks', [])

            if not bids or not asks:
                raise ValueError("Insufficient orderbook depth")

            best_bid = float(bids[0]['price'])
            best_ask = float(asks[0]['price'])
            mid_price = (best_bid + best_ask) / 2
            spread = best_ask - best_bid

            # Tick alignment (money-path correctness): py-clob-client 0.34.6
            # silently rounds the submitted price to the market tick
            # (OrderBuilder.get_order_amounts: round_normal). A suggestion
            # that is not a tick multiple becomes a DIFFERENT order (0.525 ->
            # 0.52 on a 0.01 book: a mid SELL crosses the book and executes
            # at the bid; a passive BUY lands ON the bid, losing the intent).
            # Every computed suggestion is therefore aligned in Decimal FROM
            # THE WIRE STRINGS. Books without a usable tick_size field keep
            # the legacy behavior (identity) - the pinned tickless fixtures
            # of the sibling suites depend on it.
            tick = parse_tick_size(orderbook.get('tick_size'))

            side_upper = side.upper()
            strategy_lower = strategy.lower()

            # Calculate suggested price based on strategy
            if side_upper == 'BUY':
                if strategy_lower == 'aggressive':
                    # Buy at ask (immediate execution)
                    suggested_price = best_ask
                    reasoning = f"Aggressive buy at best ask {best_ask:.4f} for immediate execution"
                elif strategy_lower == 'passive':
                    # Place bid slightly above current best bid: the smallest
                    # tick-aligned price STRICTLY above the best bid.
                    if tick is not None:
                        bid_d = Decimal(bids[0]['price'])
                        ask_d = Decimal(asks[0]['price'])
                        spread_d = ask_d - bid_d
                        cand = bid_d + spread_d * Decimal('0.1')
                        aligned = (cand / tick).to_integral_value(
                            rounding=ROUND_CEILING
                        ) * tick
                        if aligned <= bid_d:
                            aligned += tick
                        suggested_price = float(aligned)
                    else:
                        suggested_price = best_bid + (spread * 0.1)
                    reasoning = f"Passive buy at {suggested_price:.4f}, above best bid {best_bid:.4f}"
                else:  # mid
                    # Place order at mid price: ROUND_FLOOR so the BUY never
                    # crosses the ask (an aligned mid is the identity).
                    if tick is not None:
                        bid_d = Decimal(bids[0]['price'])
                        ask_d = Decimal(asks[0]['price'])
                        mid_d = (bid_d + ask_d) / 2
                        aligned = (mid_d / tick).to_integral_value(
                            rounding=ROUND_FLOOR
                        ) * tick
                        suggested_price = float(aligned)
                    else:
                        suggested_price = mid_price
                    reasoning = f"Mid-price buy at {suggested_price:.4f} (bid: {best_bid:.4f}, ask: {best_ask:.4f})"
            else:  # SELL
                if strategy_lower == 'aggressive':
                    # Sell at bid (immediate execution)
                    suggested_price = best_bid
                    reasoning = f"Aggressive sell at best bid {best_bid:.4f} for immediate execution"
                elif strategy_lower == 'passive':
                    # Place ask slightly below current best ask: the largest
                    # tick-aligned price STRICTLY below the best ask.
                    if tick is not None:
                        bid_d = Decimal(bids[0]['price'])
                        ask_d = Decimal(asks[0]['price'])
                        spread_d = ask_d - bid_d
                        cand = ask_d - spread_d * Decimal('0.1')
                        aligned = (cand / tick).to_integral_value(
                            rounding=ROUND_FLOOR
                        ) * tick
                        if aligned >= ask_d:
                            aligned -= tick
                        suggested_price = float(aligned)
                    else:
                        suggested_price = best_ask - (spread * 0.1)
                    reasoning = f"Passive sell at {suggested_price:.4f}, below best ask {best_ask:.4f}"
                else:  # mid
                    # Place order at mid price: ROUND_CEILING so the SELL
                    # never crosses the bid (an aligned mid is the identity).
                    if tick is not None:
                        bid_d = Decimal(bids[0]['price'])
                        ask_d = Decimal(asks[0]['price'])
                        mid_d = (bid_d + ask_d) / 2
                        aligned = (mid_d / tick).to_integral_value(
                            rounding=ROUND_CEILING
                        ) * tick
                        suggested_price = float(aligned)
                    else:
                        suggested_price = mid_price
                    reasoning = f"Mid-price sell at {suggested_price:.4f} (bid: {best_bid:.4f}, ask: {best_ask:.4f})"

            # Calculate estimated fill probability (simplified)
            if strategy_lower == 'aggressive':
                fill_probability = 0.95
            elif strategy_lower == 'passive':
                fill_probability = 0.4
            else:
                fill_probability = 0.7

            # Calculate expected cost/proceeds
            size_shares = size / suggested_price
            expected_value = size_shares * suggested_price

            market_context: Dict[str, Any] = {
                "best_bid": best_bid,
                "best_ask": best_ask,
                "mid_price": mid_price,
                "spread": spread,
                "spread_pct": (spread / mid_price) * 100,
            }
            if tick is not None:
                market_context["tick_size"] = str(tick)

            return {
                "success": True,
                "suggested_price": suggested_price,
                "strategy": strategy,
                "reasoning": reasoning,
                "market_context": market_context,
                "order_details": {
                    "outcome": outcome_label,
                    "side": side,
                    "size_usd": size,
                    "estimated_shares": size_shares,
                    "expected_value": expected_value,
                    "estimated_fill_probability": fill_probability
                }
            }

        except Exception as e:
            await _note_clob_429_cat(self.rate_limiter, e, EndpointCategory.MARKET_DATA)
            logger.error(f"Failed to suggest order price: {e}")
            return {
                "success": False,
                "error": str(e)
            }

    # ========== ORDER MANAGEMENT TOOLS ==========

    async def get_order_status(
        self,
        order_id: str
    ) -> Dict[str, Any]:
        """
        Check status of a specific order.

        Args:
            order_id: Order ID to check

        Returns:
            Dict with order details and fill status
        """
        try:
            await self.rate_limiter.acquire(EndpointCategory.CLOB_GENERAL)

            # Get all orders and find the specific one
            orders = await self.client.get_orders()

            for order in orders:
                if order.get('id') == order_id or order.get('orderID') == order_id:
                    filled_amount = float(order.get('sizeMatched', 0))
                    total_amount = float(order.get('originalSize', order.get('size', 0)))

                    fill_percentage = (filled_amount / total_amount * 100) if total_amount > 0 else 0

                    return {
                        "success": True,
                        "order_id": order_id,
                        "status": order.get('status', 'unknown'),
                        "fill_status": {
                            "filled": filled_amount,
                            "total": total_amount,
                            "remaining": total_amount - filled_amount,
                            "fill_percentage": fill_percentage
                        },
                        "details": order
                    }

            return {
                "success": False,
                "error": f"Order {order_id} not found",
                "order_id": order_id
            }

        except Exception as e:
            await _note_clob_429_cat(self.rate_limiter, e, EndpointCategory.CLOB_GENERAL)
            logger.error(f"Failed to get order status: {e}")
            return {
                "success": False,
                "error": str(e),
                "order_id": order_id
            }

    async def get_open_orders(
        self,
        market_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Get all active/open orders.

        Args:
            market_id: Optional market filter

        Returns:
            Dict with list of open orders
        """
        try:
            await self.rate_limiter.acquire(EndpointCategory.CLOB_GENERAL)

            orders = await self.client.get_orders(market=market_id)

            # Filter for open orders only
            open_orders = [
                order for order in orders
                if order.get('status') in ['open', 'live', 'pending']
            ]

            # Organize by market
            by_market: Dict[str, List[Dict[str, Any]]] = {}
            for order in open_orders:
                market = order.get('market', 'unknown')
                if market not in by_market:
                    by_market[market] = []
                by_market[market].append(order)

            return {
                "success": True,
                "total_open_orders": len(open_orders),
                "markets": len(by_market),
                "orders": open_orders,
                "by_market": by_market
            }

        except Exception as e:
            await _note_clob_429_cat(self.rate_limiter, e, EndpointCategory.CLOB_GENERAL)
            logger.error(f"Failed to get open orders: {e}")
            return {
                "success": False,
                "error": str(e)
            }

    async def get_order_history(
        self,
        market_id: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        limit: int = 100
    ) -> Dict[str, Any]:
        """
        Get historical orders.

        Args:
            market_id: Optional market filter
            start_date: Start date (ISO format)
            end_date: End date (ISO format)
            limit: Maximum number of orders (default 100)

        Returns:
            Dict with order history
        """
        try:
            await self.rate_limiter.acquire(EndpointCategory.CLOB_GENERAL)

            orders = await self.client.get_orders(market=market_id)

            # Filter by date if provided
            if start_date or end_date:
                filtered_orders = []
                start_dt = _parse_utc_timestamp(start_date) if start_date else None
                end_dt = (
                    _parse_utc_timestamp(end_date, is_end_bound=True)
                    if end_date
                    else None
                )

                for order in orders:
                    order_time_raw = (
                        order.get('timestamp')
                        if order.get('timestamp') is not None
                        else order.get('created_at')
                    )
                    if order_time_raw is not None and order_time_raw != "":
                        try:
                            order_time = _parse_utc_timestamp(order_time_raw)
                            if start_dt and order_time < start_dt:
                                continue
                            if end_dt and order_time > end_dt:
                                continue
                            filtered_orders.append(order)
                        except (ValueError, TypeError, KeyError, OSError):
                            filtered_orders.append(order)

                orders = filtered_orders

            # Apply limit
            orders = orders[:limit]

            # Calculate statistics
            total_volume = sum(
                float(o.get('size', 0)) * float(o.get('price', 0))
                for o in orders
            )

            filled_orders = [o for o in orders if o.get('status') == 'filled']
            cancelled_orders = [o for o in orders if o.get('status') == 'cancelled']

            return {
                "success": True,
                "total_orders": len(orders),
                "filled": len(filled_orders),
                "cancelled": len(cancelled_orders),
                "total_volume_usd": total_volume,
                "orders": orders
            }

        except Exception as e:
            await _note_clob_429_cat(self.rate_limiter, e, EndpointCategory.CLOB_GENERAL)
            logger.error(f"Failed to get order history: {e}")
            return {
                "success": False,
                "error": str(e)
            }

    async def cancel_order(
        self,
        order_id: str
    ) -> Dict[str, Any]:
        """
        Cancel a specific order.

        Args:
            order_id: Order ID to cancel

        Returns:
            Dict with cancellation confirmation
        """
        try:
            await self.rate_limiter.acquire(EndpointCategory.TRADING_BURST)

            response = await self.client.cancel_order(order_id)

            return {
                "success": True,
                "order_id": order_id,
                "cancelled": True,
                "response": response,
                "timestamp": datetime.now(timezone.utc).isoformat()
            }

        except Exception as e:
            await _note_clob_429_cat(self.rate_limiter, e, EndpointCategory.TRADING_BURST)
            logger.error(f"Failed to cancel order {order_id}: {e}")
            return {
                "success": False,
                "error": str(e),
                "order_id": order_id
            }

    async def cancel_market_orders(
        self,
        market_id: str,
        asset_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Cancel all orders in a specific market.

        Args:
            market_id: Market condition ID
            asset_id: Optional asset/token filter

        Returns:
            Dict with list of cancelled orders
        """
        try:
            await self.rate_limiter.acquire(EndpointCategory.TRADING_BURST)

            # Get open orders for market
            orders = await self.client.get_orders(market=market_id, asset_id=asset_id)

            open_orders = [
                o for o in orders
                if o.get('status') in ['open', 'live', 'pending']
            ]

            if not open_orders:
                return {
                    "success": True,
                    "message": "No open orders to cancel",
                    "market_id": market_id,
                    "cancelled_count": 0
                }

            # Cancel each order
            cancelled = []
            failed = []

            for order in open_orders:
                order_id = order.get('id') or order.get('orderID')
                if order_id is None:
                    logger.error(
                        "Order without id/orderID cannot be cancelled"
                    )
                    failed.append({
                        "order_id": None,
                        "error": "order has no id/orderID field",
                    })
                    continue
                try:
                    await self.client.cancel_order(order_id)
                    cancelled.append(order_id)
                except Exception as e:
                    await _note_clob_429_cat(self.rate_limiter, e, EndpointCategory.TRADING_BURST)
                    logger.error(f"Failed to cancel order {order_id}: {e}")
                    failed.append({"order_id": order_id, "error": str(e)})

            return {
                "success": True,
                "market_id": market_id,
                "cancelled_count": len(cancelled),
                "failed_count": len(failed),
                "cancelled_orders": cancelled,
                "failed_orders": failed
            }

        except Exception as e:
            await _note_clob_429_cat(self.rate_limiter, e, EndpointCategory.TRADING_BURST)
            logger.error(f"Failed to cancel market orders: {e}")
            return {
                "success": False,
                "error": str(e),
                "market_id": market_id
            }

    async def cancel_all_orders(self) -> Dict[str, Any]:
        """
        Cancel all open orders across all markets.

        Returns:
            Dict with count of cancelled orders
        """
        try:
            await self.rate_limiter.acquire(EndpointCategory.TRADING_BURST)

            response = await self.client.cancel_all_orders()

            # Count cancelled orders
            cancelled_count = 0
            if isinstance(response, dict):
                cancelled_count = len(response.get('cancelled', []))
            elif isinstance(response, list):
                cancelled_count = len(response)

            return {
                "success": True,
                "cancelled_count": cancelled_count,
                "response": response,
                "timestamp": datetime.now(timezone.utc).isoformat()
            }

        except Exception as e:
            await _note_clob_429_cat(self.rate_limiter, e, EndpointCategory.TRADING_BURST)
            logger.error(f"Failed to cancel all orders: {e}")
            return {
                "success": False,
                "error": str(e)
            }

    # ========== SMART TRADING TOOLS ==========

    async def execute_smart_trade(
        self,
        market_id: str,
        intent: str,
        max_budget: float,
        outcome: Optional[str] = None,
        confirm: bool = False
    ) -> Dict[str, Any]:
        """
        AI-powered trade execution with natural language intent.

        Analyzes market and executes best strategy (limit, market, or split orders).

        Args:
            market_id: Market condition ID
            intent: Natural language intent (e.g., "Buy YES at good price up to $100")
            max_budget: Maximum budget in USD
            outcome: Outcome to trade, e.g. 'Yes', 'No', 'Lakers'. Required for
                markets that are not Yes/No.

        Returns:
            Dict with execution summary
        """
        try:
            logger.info(f"Smart trade execution: '{intent}' with budget ${max_budget}")

            # Parse intent to extract side and strategy
            intent_lower = intent.lower()

            # Determine side
            if 'buy' in intent_lower:
                side = 'BUY'
            elif 'sell' in intent_lower:
                side = 'SELL'
            else:
                raise ValueError("Cannot determine BUY or SELL from intent")

            # Determine strategy
            if any(word in intent_lower for word in ['fast', 'quick', 'now', 'immediately']):
                strategy = 'aggressive'
            elif any(word in intent_lower for word in ['patient', 'slow', 'good price', 'wait']):
                strategy = 'passive'
            else:
                strategy = 'mid'

            # Get price suggestion
            price_suggestion = await self.suggest_order_price(
                market_id=market_id,
                side=side,
                size=max_budget,
                strategy=strategy,
                outcome=outcome
            )

            if not price_suggestion.get('success'):
                raise ValueError(f"Failed to get price suggestion: {price_suggestion.get('error')}")

            suggested_price = price_suggestion['suggested_price']
            fill_probability = price_suggestion['order_details']['estimated_fill_probability']

            # Decide execution strategy
            execution_plan = []

            if fill_probability > 0.8 or strategy == 'aggressive':
                # Single aggressive order
                execution_plan.append({
                    "type": "market_order" if strategy == 'aggressive' else "limit_order",
                    "price": suggested_price,
                    "size": max_budget,
                    "reasoning": "High fill probability, executing as single order"
                })
            else:
                # Split into multiple orders for better execution
                split_count = 2
                size_per_order = max_budget / split_count
                tick = parse_tick_size(
                    price_suggestion.get("market_context", {}).get("tick_size")
                )
                step = tick if tick is not None else Decimal("0.01")
                low = tick if tick is not None else Decimal("0.01")
                high = (Decimal("1") - tick) if tick is not None else Decimal("0.99")
                base_price_d = Decimal(str(suggested_price))

                for i in range(split_count):
                    # Step in Decimal by the book tick size so IEEE-754 drift
                    # (e.g. 0.56 + 0.01 == 0.5700000000000001) cannot trip tick validation.
                    delta = (step * i) if side == 'BUY' else -(step * i)
                    adjusted_price = float(max(low, min(high, base_price_d + delta)))

                    execution_plan.append({
                        "type": "limit_order",
                        "price": adjusted_price,
                        "size": size_per_order,
                        "reasoning": f"Split order {i+1}/{split_count} for better execution"
                    })

            # Execute orders
            executed_orders = []
            total_executed_value = 0.0

            for plan in execution_plan:
                if plan['type'] == 'market_order':
                    result = await self.create_market_order(
                        market_id=market_id,
                        side=side,
                        size=plan['size'],
                        outcome=outcome,
                        confirm=confirm
                    )
                else:
                    result = await self.create_limit_order(
                        market_id=market_id,
                        side=side,
                        price=plan['price'],
                        size=plan['size'],
                        order_type='GTC',
                        outcome=outcome,
                        confirm=confirm
                    )

                executed_orders.append(result)
                if result.get('success'):
                    total_executed_value += plan['size']

            successful_orders = [o for o in executed_orders if o.get('success')]
            awaiting_confirmation = [
                o for o in executed_orders
                if o.get('status') == 'confirmation_required'
            ]

            # Report the gate at the top level. Otherwise a caller sees
            # success=True and assumes the trade went through when nothing did.
            result = {
                "success": bool(successful_orders),
                "intent": intent,
                "strategy": strategy,
                "execution_summary": {
                    "total_orders": len(execution_plan),
                    "successful": len(successful_orders),
                    "awaiting_confirmation": len(awaiting_confirmation),
                    "failed": (
                        len(executed_orders)
                        - len(successful_orders)
                        - len(awaiting_confirmation)
                    ),
                    "total_value": total_executed_value,
                    "budget_used": (total_executed_value / max_budget) * 100
                },
                "execution_plan": execution_plan,
                "executed_orders": executed_orders,
                "price_analysis": price_suggestion
            }

            if awaiting_confirmation and not successful_orders:
                result["status"] = "confirmation_required"
                result["message"] = (
                    f"No order was placed: {len(awaiting_confirmation)} of "
                    f"{len(execution_plan)} require confirmation. Call again with "
                    "confirm=true to execute."
                )

            return result

        except Exception as e:
            logger.error(f"Smart trade execution failed: {e}")
            return {
                "success": False,
                "error": str(e),
                "intent": intent,
                "max_budget": max_budget
            }

    async def rebalance_position(
        self,
        market_id: str,
        target_size: Optional[float] = None,
        max_slippage: float = 0.02,
        outcome: Optional[str] = None,
        confirm: bool = False
    ) -> Dict[str, Any]:
        """
        Adjust position to target size (or close if target_size is None).

        Args:
            market_id: Market condition ID
            target_size: Target position size in USD (None to close)
            max_slippage: Maximum acceptable slippage (default 2%)
            outcome: Outcome to rebalance, e.g. 'Yes', 'No', 'Lakers'. Required
                for markets that are not Yes/No.

        Returns:
            Dict with rebalance summary
        """
        try:
            logger.info(f"Rebalancing position in market {market_id} to target ${target_size}")

            # Get current position scoped to the requested outcome
            positions_data = await self.client.get_positions()

            current_size = 0.0
            market: Optional[Dict[str, Any]] = None
            resolved_token: Optional[Tuple[str, str]] = None
            market_positions = [
                pos for pos in positions_data
                if pos.get('market') == market_id
                or pos.get('condition_id') == market_id
                or pos.get('conditionId') == market_id
            ]
            target_outcome = (outcome if outcome is not None else "Yes").strip().casefold()
            if any(
                (pos.get('asset_id') or pos.get('asset')) and not pos.get('outcome')
                for pos in market_positions
            ) or (
                outcome is None
                and any(pos.get('outcome') is not None for pos in market_positions)
            ):
                market = await self.client.get_market(market_id)
                resolved_token = resolve_token_id(market, outcome, market_id)
                target_outcome = resolved_token[1].strip().casefold()

            for pos in market_positions:
                pos_token = pos.get('asset_id') or pos.get('asset')
                pos_outcome = pos.get('outcome')
                if resolved_token is not None and pos_token:
                    if str(pos_token) != str(resolved_token[0]):
                        continue
                elif pos_outcome is not None:
                    if str(pos_outcome).strip().casefold() != target_outcome:
                        continue
                current_size += float(pos.get('size', 0)) * float(pos.get('price', 0))

            if target_size is None:
                target_size = 0.0

            # Calculate required adjustment
            adjustment = target_size - current_size

            if abs(adjustment) < 1.0:  # Less than $1 difference
                return {
                    "success": True,
                    "message": "Position already at target",
                    "current_size": current_size,
                    "target_size": target_size,
                    "adjustment_needed": adjustment
                }

            # Determine side and size
            if adjustment > 0:
                # Need to buy more
                side = 'BUY'
                size = abs(adjustment)
            else:
                # Need to sell
                side = 'SELL'
                size = abs(adjustment)

            # Get market data for slippage check
            if market is None:
                market = await self.client.get_market(market_id)
            if resolved_token is None:
                resolved_token = resolve_token_id(market, outcome, market_id)
            token_id, outcome_label = resolved_token
            orderbook = await self.client.get_orderbook(token_id)

            bids = orderbook.get('bids', [])
            asks = orderbook.get('asks', [])
            if side == 'BUY' and not asks:
                raise ValueError("No asks available in orderbook to execute BUY rebalance")
            if side == 'SELL' and not bids:
                raise ValueError("No bids available in orderbook to execute SELL rebalance")

            best_bid = float(bids[0]['price']) if bids else 0.0
            best_ask = float(asks[0]['price']) if asks else 1.0
            mid_price = (best_bid + best_ask) / 2
            if mid_price <= 0:
                raise ValueError("Orderbook mid price must be positive")

            # Calculate expected execution price
            if side == 'BUY':
                expected_price = best_ask
                max_price = mid_price * (1 + max_slippage)
                if expected_price > max_price:
                    raise ValueError(
                        f"Slippage too high: expected {expected_price:.4f} > "
                        f"max {max_price:.4f}"
                    )
            else:
                expected_price = best_bid
                min_price = mid_price * (1 - max_slippage)
                if expected_price < min_price:
                    raise ValueError(
                        f"Slippage too high: expected {expected_price:.4f} < "
                        f"min {min_price:.4f}"
                    )

            # Execute rebalancing order
            logger.info(f"Rebalancing: {side} ${size} @ ~{expected_price:.4f}")

            result = await self.create_limit_order(
                market_id=market_id,
                side=side,
                price=expected_price,
                size=size,
                order_type='GTC',
                outcome=outcome_label,
                confirm=confirm
            )

            rebalance_result = {
                "success": result.get('success', False),
                "rebalance_summary": {
                    "current_size": current_size,
                    "target_size": target_size,
                    "adjustment": adjustment,
                    "outcome": outcome_label,
                    "side": side,
                    "size": size,
                    "execution_price": expected_price,
                    "mid_price": mid_price,
                    "slippage": abs(expected_price - mid_price) / mid_price
                },
                "order_result": result
            }

            # Surface the gate at the top level so the caller does not have to
            # dig into order_result to learn nothing was placed.
            if result.get('status') == 'confirmation_required':
                rebalance_result["status"] = "confirmation_required"
                rebalance_result["message"] = (
                    "Rebalance order not placed - call again with confirm=true."
                )

            return rebalance_result

        except Exception as e:
            await _note_clob_429_cat(self.rate_limiter, e, EndpointCategory.MARKET_DATA)
            logger.error(f"Position rebalancing failed: {e}")
            return {
                "success": False,
                "error": str(e),
                "market_id": market_id,
                "target_size": target_size
            }

    # ========== HELPER METHODS ==========

    def _convert_positions(
        self,
        positions_data: List[Dict[str, Any]]
    ) -> List[Position]:
        """Convert raw position data to Position objects."""
        positions = []

        for pos_data in positions_data:
            try:
                position = Position(
                    token_id=pos_data.get('asset_id', ''),
                    market_id=pos_data.get('market', ''),
                    size=float(pos_data.get('size', 0)),
                    avg_price=float(pos_data.get('avg_price', 0)),
                    current_price=float(pos_data.get('current_price', pos_data.get('avg_price', 0))),
                    unrealized_pnl=float(pos_data.get('unrealized_pnl', 0))
                )
                positions.append(position)
            except Exception as e:
                logger.warning(f"Failed to convert position: {e}")
                continue

        return positions


def get_tool_definitions() -> List[types.Tool]:
    """
    Get MCP tool definitions for all trading tools.

    Returns:
        List of Tool definitions
    """
    return [
        # Order Creation Tools
        types.Tool(
            name="create_limit_order",
            description=(
                "Create a limit order on Polymarket. "
                "Validates order against safety limits before execution. "
                "Supports GTC, GTD, FOK, and FAK order types."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "market_id": {
                        "type": "string",
                        "description": "Market condition ID"
                    },
                    "side": {
                        "type": "string",
                        "enum": ["BUY", "SELL"],
                        "description": "Order side"
                    },
                    "price": {
                        "type": "number",
                        "minimum": LIMIT_PRICE_MIN,
                        "maximum": LIMIT_PRICE_MAX,
                        "description": "Limit price (0.01-0.99)"
                    },
                    "size": {
                        "type": "number",
                        "minimum": ORDER_SIZE_MIN,
                        "description": "Order size in USD"
                    },
                    "order_type": {
                        "type": "string",
                        "enum": VALID_ORDER_TYPES,
                        "default": "GTC",
                        "description": "Order type"
                    },
                    "expiration": {
                        "type": "integer",
                        "description": "Unix timestamp for GTD orders (optional)"
                    },
                    "confirm": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Set true to place an order that requires confirmation. "
                            "Without it the order is described back to you instead "
                            "of being placed."
                        )
                    },
                    "outcome": {
                        "type": "string",
                        "description": (
                            "Outcome to trade, e.g. 'Yes', 'No', 'Lakers'. "
                            "Defaults to 'Yes' on Yes/No markets; required for "
                            "sports and other multi-outcome markets."
                        )
                    }
                },
                "required": ["market_id", "side", "price", "size"]
            }
        ),
        types.Tool(
            name="create_market_order",
            description=(
                "Execute market order at best available price using FOK. "
                "Provides immediate execution at current market price."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "market_id": {
                        "type": "string",
                        "description": "Market condition ID"
                    },
                    "side": {
                        "type": "string",
                        "enum": ["BUY", "SELL"],
                        "description": "Order side"
                    },
                    "size": {
                        "type": "number",
                        "minimum": 1,
                        "description": "Order size in USD"
                    },
                    "confirm": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Set true to place an order that requires confirmation. "
                            "Without it the order is described back to you instead "
                            "of being placed."
                        )
                    },
                    "outcome": {
                        "type": "string",
                        "description": (
                            "Outcome to trade, e.g. 'Yes', 'No', 'Lakers'. "
                            "Defaults to 'Yes' on Yes/No markets; required for "
                            "sports and other multi-outcome markets."
                        )
                    }
                },
                "required": ["market_id", "side", "size"]
            }
        ),
        types.Tool(
            name="create_batch_orders",
            description=(
                "Submit multiple orders in batch. "
                "Each order is validated against safety limits. "
                "Returns results for each individual order."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "orders": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "market_id": {"type": "string"},
                                "side": {"type": "string", "enum": ["BUY", "SELL"]},
                                "price": {
                                    "type": "number",
                                    "minimum": LIMIT_PRICE_MIN,
                                    "maximum": LIMIT_PRICE_MAX,
                                    "description": "Limit price (0.01-0.99)"
                                },
                                "size": {
                                    "type": "number",
                                    "minimum": ORDER_SIZE_MIN,
                                    "description": "Order size in USD"
                                },
                                "order_type": {
                                    "type": "string",
                                    "enum": VALID_ORDER_TYPES
                                },
                                "expiration": {
                                    "type": "integer",
                                    "description": "Unix timestamp for GTD orders (optional)"
                                },
                                "outcome": {"type": "string"}
                            },
                            "required": ["market_id", "side", "price", "size"]
                        },
                        "description": "List of orders to submit"
                    }
                },
                "required": ["orders"]
            }
        ),
        types.Tool(
            name="suggest_order_price",
            description=(
                "AI analyzes orderbook and suggests optimal price for order. "
                "Supports aggressive (immediate), passive (patient), and mid strategies."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "market_id": {
                        "type": "string",
                        "description": "Market condition ID"
                    },
                    "side": {
                        "type": "string",
                        "enum": ["BUY", "SELL"],
                        "description": "Order side"
                    },
                    "size": {
                        "type": "number",
                        "description": "Order size in USD"
                    },
                    "strategy": {
                        "type": "string",
                        "enum": ["aggressive", "passive", "mid"],
                        "default": "mid",
                        "description": "Pricing strategy"
                    },
                    "outcome": {
                        "type": "string",
                        "description": (
                            "Outcome to price, e.g. 'Yes', 'No', 'Lakers'. "
                            "Defaults to 'Yes' on Yes/No markets; required for "
                            "sports and other multi-outcome markets."
                        )
                    }
                },
                "required": ["market_id", "side", "size"]
            }
        ),

        # Order Management Tools
        types.Tool(
            name="get_order_status",
            description="Check status and fill details of a specific order.",
            inputSchema={
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "string",
                        "description": "Order ID to check"
                    }
                },
                "required": ["order_id"]
            }
        ),
        types.Tool(
            name="get_open_orders",
            description="Get all active/open orders, optionally filtered by market.",
            inputSchema={
                "type": "object",
                "properties": {
                    "market_id": {
                        "type": "string",
                        "description": "Optional market filter"
                    }
                }
            }
        ),
        types.Tool(
            name="get_order_history",
            description="Get historical orders with optional filters for market and date range.",
            inputSchema={
                "type": "object",
                "properties": {
                    "market_id": {
                        "type": "string",
                        "description": "Optional market filter"
                    },
                    "start_date": {
                        "type": "string",
                        "description": "Start date (ISO format)"
                    },
                    "end_date": {
                        "type": "string",
                        "description": "End date (ISO format)"
                    },
                    "limit": {
                        "type": "integer",
                        "default": 100,
                        "description": "Maximum number of orders"
                    }
                }
            }
        ),
        types.Tool(
            name="cancel_order",
            description="Cancel a specific open order by ID.",
            inputSchema={
                "type": "object",
                "properties": {
                    "order_id": {
                        "type": "string",
                        "description": "Order ID to cancel"
                    }
                },
                "required": ["order_id"]
            }
        ),
        types.Tool(
            name="cancel_market_orders",
            description="Cancel all open orders in a specific market.",
            inputSchema={
                "type": "object",
                "properties": {
                    "market_id": {
                        "type": "string",
                        "description": "Market condition ID"
                    },
                    "asset_id": {
                        "type": "string",
                        "description": "Optional asset/token filter"
                    }
                },
                "required": ["market_id"]
            }
        ),
        types.Tool(
            name="cancel_all_orders",
            description="Cancel all open orders across all markets. Use with caution.",
            inputSchema={
                "type": "object",
                "properties": {}
            }
        ),

        # Smart Trading Tools
        types.Tool(
            name="execute_smart_trade",
            description=(
                "AI-powered trade execution with natural language intent. "
                "Analyzes market and executes optimal strategy (limit, market, or split orders). "
                "Example: 'Buy YES at good price up to $100'"
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "market_id": {
                        "type": "string",
                        "description": "Market condition ID"
                    },
                    "intent": {
                        "type": "string",
                        "description": "Natural language trading intent"
                    },
                    "max_budget": {
                        "type": "number",
                        "description": "Maximum budget in USD"
                    },
                    "confirm": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Set true to place an order that requires confirmation. "
                            "Without it the order is described back to you instead "
                            "of being placed."
                        )
                    },
                    "outcome": {
                        "type": "string",
                        "description": (
                            "Outcome to trade, e.g. 'Yes', 'No', 'Lakers'. "
                            "Defaults to 'Yes' on Yes/No markets; required for "
                            "sports and other multi-outcome markets."
                        )
                    }
                },
                "required": ["market_id", "intent", "max_budget"]
            }
        ),
        types.Tool(
            name="rebalance_position",
            description=(
                "Adjust position to target size or close position entirely. "
                "Automatically calculates required trades and validates slippage."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "market_id": {
                        "type": "string",
                        "description": "Market condition ID"
                    },
                    "target_size": {
                        "type": "number",
                        "description": "Target position size in USD (null to close)"
                    },
                    "max_slippage": {
                        "type": "number",
                        "default": 0.02,
                        "description": "Maximum acceptable slippage (0.02 = 2%)"
                    },
                    "confirm": {
                        "type": "boolean",
                        "default": False,
                        "description": (
                            "Set true to place an order that requires confirmation. "
                            "Without it the order is described back to you instead "
                            "of being placed."
                        )
                    },
                    "outcome": {
                        "type": "string",
                        "description": (
                            "Outcome to rebalance, e.g. 'Yes', 'No', 'Lakers'. "
                            "Defaults to 'Yes' on Yes/No markets; required for "
                            "sports and other multi-outcome markets."
                        )
                    }
                },
                "required": ["market_id"]
            }
        ),
    ]
