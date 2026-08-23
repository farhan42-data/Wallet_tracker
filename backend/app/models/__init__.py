"""SQLAlchemy models — the persistent data layer.

All models use UTC timestamps, explicit status fields, and proper
foreign key relationships. The schema is designed for wallet + timestamp
and transaction signature query patterns.
"""

from app.models.base import Base
from app.models.user import User
from app.models.wallet import TrackedWallet, WalletProfile, WalletMetrics
from app.models.transaction import WalletTransaction, WalletTrade
from app.models.token import Token, TokenMarketSnapshot
from app.models.decision import Signal, Decision, RiskEvent
from app.models.execution_wallet import (
    ExecutionWallet,
    ExecutionWalletKind,
    SolanaNetwork,
)
from app.models.trace import PipelineTrace
from app.models.ingestion import ACTIVE_JOB_STATES, IngestionJob
from app.models.inbox import (
    EventObservation,
    ObservationState,
    ProcessingAttempt,
)
from app.models.position import (
    SourceWalletPosition,
    UserPosition,
    PositionEvent,
    TradeIntent,
    Execution,
    PaperOrder,
    PaperPosition,
)
from app.models.backtest import BacktestRun, BacktestTrade, BacktestMetrics
from app.models.system import (
    StrategyConfig,
    RiskConfig,
    PortfolioSnapshot,
    SystemEvent,
    AuditLog,
)

__all__ = [
    "Base",
    "User",
    "TrackedWallet",
    "WalletProfile",
    "WalletMetrics",
    "WalletTransaction",
    "WalletTrade",
    "Token",
    "TokenMarketSnapshot",
    "Signal",
    "Decision",
    "RiskEvent",
    "ExecutionWallet",
    "ExecutionWalletKind",
    "SolanaNetwork",
    "PipelineTrace",
    "IngestionJob",
    "ACTIVE_JOB_STATES",
    "EventObservation",
    "ObservationState",
    "ProcessingAttempt",
    "SourceWalletPosition",
    "UserPosition",
    "PositionEvent",
    "TradeIntent",
    "Execution",
    "PaperOrder",
    "PaperPosition",
    "BacktestRun",
    "BacktestTrade",
    "BacktestMetrics",
    "StrategyConfig",
    "RiskConfig",
    "PortfolioSnapshot",
    "SystemEvent",
    "AuditLog",
]
