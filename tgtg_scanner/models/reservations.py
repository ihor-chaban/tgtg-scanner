import logging
from collections.abc import Callable
from dataclasses import dataclass, replace

from tgtg_scanner.errors import TgtgAPIError
from tgtg_scanner.models.item import Item
from tgtg_scanner.tgtg_client import TgtgClient

log = logging.getLogger("tgtg")

# Order rejections where ordering fewer bags can succeed: part of the stock is already
# sold, or the store limits the bags per customer.
_STEP_DOWN_STATES = {"INSUFFICIENT_STOCK", "OVER_USER_WINDOW_LIMIT"}


@dataclass
class Order:
    id: str
    item_id: str
    amount: int
    display_name: str


@dataclass
class Reservation:
    item_id: str
    amount: int
    display_name: str


@dataclass
class OrderRequest:
    """Request to order an item immediately, up to the given amount."""

    item_id: str
    display_name: str
    max_amount: int


class Reservations:
    def __init__(self, client: TgtgClient) -> None:
        self.client = client
        self.reservation_query: list[Reservation] = []
        self.active_orders: dict[str, Order] = {}

    def reserve(self, item_id: str, display_name: str, amount: int = 1) -> None:
        """Create a new reservation or increase the amount in the existing reservation

        Args:
            item_id (str): Item ID
            display_name (str): Item display name
            amount (int, optional): Amount. Defaults to 1.

        """
        for reservation in self.reservation_query:
            if reservation.item_id == item_id:
                reservation.amount += amount
                break
        else:
            self.reservation_query.append(Reservation(item_id, amount, display_name))

    def make_orders(self, state: dict[str, Item], callback: Callable[[Reservation], None]) -> None:
        """Create orders for reservations.

        Orders as many bags as possible right away: if the full amount fails
        (e.g. stock already partly sold or a per-order limit), retries with
        one bag less instead of waiting for the next scan.

        Args:
            state (Dict[str, Item]): Current item state
            callback (Callable[[Reservation], None]): Callback for each order

        """
        remaining: list[Reservation] = []
        for reservation in self.reservation_query:
            item = state.get(reservation.item_id)
            if item and item.items_available > 0:
                try:
                    order = self.order_now(
                        reservation.item_id,
                        reservation.display_name,
                        min(reservation.amount, item.items_available),
                    )
                except Exception as exc:
                    log.warning("Order failed: %s", exc)
                else:
                    ordered = replace(reservation, amount=order.amount)
                    reservation.amount -= ordered.amount
                    if reservation.amount > 0:
                        remaining.append(reservation)
                    # Notification failures must never cause a successful order to be retried.
                    try:
                        callback(ordered)
                    except Exception as exc:
                        log.warning("Reservation notification failed: %s", exc)
                    continue
            remaining.append(reservation)
        self.reservation_query = remaining

    def order_now(self, item_id: str, display_name: str, max_amount: int) -> Order:
        """Order an item immediately, as many bags as possible.

        Starts with max_amount and lowers it by one when the order is rejected
        because of the stock or the per-customer limit. Stops at once on any other
        error (e.g. sold out, blocked or rate limited), so it doesn't send one
        request per bag when fewer bags can't help.

        Args:
            item_id (str): Item ID
            display_name (str): Item display name
            max_amount (int): Highest amount to try

        Raises:
            Exception: the error of the last attempt if no amount could be ordered,
                or the first error that a lower amount can't fix

        Returns:
            Order: the created order, with the amount actually ordered

        """
        last_exc: Exception | None = None
        for amount in range(max(max_amount, 1), 0, -1):
            try:
                return self._create_order(Reservation(item_id, amount, display_name))
            except TgtgAPIError as exc:
                if not _fewer_bags_may_help(exc):
                    raise
                log.debug("Order of %s x %s failed: %s", amount, display_name, exc)
                last_exc = exc
        raise last_exc or RuntimeError(f"Could not order {display_name}")

    def update_active_orders(self) -> None:
        """Remove orders that are not active anymore."""
        for order_id in list(self.active_orders):
            res = self.client.get_order_status(order_id)
            if res.get("state") != "RESERVED":
                del self.active_orders[order_id]

    def cancel_order(self, order_id: str) -> None:
        """Cancel an order."""
        self.client.abort_order(order_id)

    def cancel_all_reservations(self) -> None:
        """Cancel all active reservations"""
        self.reservation_query.clear()

    def cancel_all_orders(self) -> None:
        """Cancel all active orders."""
        for order_id in list(self.active_orders):
            self.cancel_order(order_id)

    def _create_order(self, reservation: Reservation) -> Order:
        res = self.client.create_order(reservation.item_id, reservation.amount)
        order_id = res.get("id")
        if not order_id:
            raise ValueError("Order response did not contain an order ID")
        order = Order(
            order_id,
            reservation.item_id,
            reservation.amount,
            reservation.display_name,
        )
        self.active_orders[order_id] = order
        return order


def _fewer_bags_may_help(exc: TgtgAPIError) -> bool:
    """Whether ordering fewer bags might succeed after this error.

    The tgtg client raises TgtgAPIError(state, content) when the API rejects the
    order and TgtgAPIError(status_code, content) for HTTP errors.
    """
    return bool(exc.args) and exc.args[0] in _STEP_DOWN_STATES
