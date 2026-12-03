"""Mini Hivo desktop integration."""

from .protocol import PROTOCOL_VERSION, HandshakeInfo, WorkspaceRecord
from .dag_scheduler import DependencyTaskScheduler
from .docker_sandbox import IsolatedDockerSandbox
from .event_bus import SessionEventBus
from .intake_router import IntakeRouter
from .mutation_journal import MutationJournal
from .project_memory import ProjectMemoryStore
from .python_verifier import PythonBehavioralVerifier
from .runtime_service import MiniHivoDesktopService
from .short_term_memory import ShortTermMemoryManager
from .storage import DesktopStorage
from .web_verifier import WebBehavioralVerifier
from .workspace_diff import RunDiffTracker
from .workspace_registry import WorkspaceRegistry

__all__ = [
    "PROTOCOL_VERSION",
    "HandshakeInfo",
    "WorkspaceRecord",
    "WorkspaceRegistry",
    "DesktopStorage",
    "SessionEventBus",
    "ShortTermMemoryManager",
    "ProjectMemoryStore",
    "MutationJournal",
    "RunDiffTracker",
    "IntakeRouter",
    "DependencyTaskScheduler",
    "IsolatedDockerSandbox",
    "WebBehavioralVerifier",
    "PythonBehavioralVerifier",
    "MiniHivoDesktopService",
]
