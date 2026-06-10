"""Interface abstraite commune à tous les brokers."""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional
from enum import Enum


class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class OrderStatus(str, Enum):
    PENDING = "PENDING"
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    CANCELLED = "CANCELLED"
    ERROR = "ERROR"


@dataclass
class Order:
    broker: str
    symbol: str
    side: OrderSide
    volume: float
    entry_price: float
    stop_loss: float
    take_profit: float
    order_id: Optional[str] = None
    status: OrderStatus = OrderStatus.PENDING
    error: Optional[str] = None


@dataclass
class Position:
    broker: str
    symbol: str
    side: OrderSide
    volume: float
    entry_price: float
    current_price: float
    stop_loss: float
    take_profit: float
    profit: float
    order_id: str


class BrokerBase(ABC):

    @abstractmethod
    async def connect(self) -> bool:
        """Établit la connexion au broker. Retourne True si succès."""

    @abstractmethod
    async def disconnect(self):
        """Ferme proprement la connexion."""

    @abstractmethod
    async def get_balance(self) -> float:
        """Retourne le solde disponible en USD."""

    @abstractmethod
    async def get_open_positions(self) -> list[Position]:
        """Retourne la liste des positions ouvertes."""

    @abstractmethod
    async def place_order(self, order: Order) -> Order:
        """Place un ordre. Retourne l'ordre mis à jour avec order_id et status."""

    @abstractmethod
    async def close_position(self, order_id: str) -> bool:
        """Ferme une position par son ID. Retourne True si succès."""

    @abstractmethod
    async def get_symbol_info(self, symbol: str) -> dict:
        """Retourne les infos du symbole : pip value, min volume, etc."""
