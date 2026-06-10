"""Classe de base abstraite pour toutes les stratégies XnTrader."""
from abc import ABC, abstractmethod


class BaseStrategy(ABC):

    @property
    @abstractmethod
    def name(self) -> str:
        """Identifiant unique de la stratégie (ex: 'MS4H', 'IVT_INTRADAY')."""

    @property
    @abstractmethod
    def symbols(self) -> list[str]:
        """Liste des instruments sur lesquels la stratégie opère."""

    @property
    @abstractmethod
    def interval_minutes(self) -> int:
        """Fréquence d'analyse en minutes."""

    @abstractmethod
    async def analyze(self, symbol: str, **kwargs) -> dict:
        """
        Analyse un instrument et retourne une décision.

        Returns dict avec au minimum :
          - symbol: str
          - action: 'BUY' | 'SELL' | 'WAIT'
          - reasoning: str
          - confidence: int (0–10)
        Et optionnellement :
          - entry_price, stop_loss, take_profit_1, take_profit_2, take_profit_3
          - risk_reward, wait_reason
        """
