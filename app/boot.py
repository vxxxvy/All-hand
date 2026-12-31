"""The services' start-up (All-hand-apps side): imports every module that installs an interface of app/ports.py.

The orchestrator set never imports these modules (tests/test_import_contract.py); a process that runs it imports
this module first, exactly once, before any run: app/main.py, the scripts, and the child processes of the tests.
Without it every interface is absent and fails closed (no vault value known, no key authority, every contract policy
refused, every approval kind of another module refused, no owner channel, no owner action), never open.
"""
from . import key_authority, vault  # noqa: F401  ports.install_key_authority / install_vault
from . import accounts, admin, browser_sessions, mcp_client, telegram  # noqa: F401  contract policies, owner channel
from . import toolsmith, whatsapp  # noqa: F401  approval kinds (ports.register_approval_kind)
from . import tool_loader  # noqa: F401  tool sources: mcp_client, toolsmith, tool_loader (ports.register_tool_source)
from . import jellykit  # noqa: F401  builtin contracts of the jellykit tools (tool_contract.register_builtin_contracts)
from . import tools  # noqa: F401  the builtin tools (ports.install_builtin_tools)
from . import ports  # noqa: E402

ports.freeze()  # directive 5, §1.1: after this every ports.install_* / register_* raises "ports frozen" (audited)
