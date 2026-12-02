"""Built-in AETHER tools."""

from aether.core.registry import ToolRegistry
from aether.tools.browser_tools import register_tools as register_browser_tools
from aether.tools.os_tools import register_tools as register_os_tools
from aether.tools.system_tools import register_tools as register_system_tools
from aether.tools.workspace_tools import register_tools as register_workspace_tools


def register_all_tools(registry: ToolRegistry) -> None:
    """Register every built-in tool without importing optional native dependencies."""
    register_browser_tools(registry)
    register_workspace_tools(registry)
    register_system_tools(registry)
    register_os_tools(registry)
