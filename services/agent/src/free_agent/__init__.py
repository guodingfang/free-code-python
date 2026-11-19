"""free_agent package (free-agent service).

Silence one third-party pending-deprecation warning that langgraph emits at import
time and that we cannot avoid from our own code:

    langgraph/checkpoint/serde/jsonplus.py:36   LC_REVIVER = Reviver()
    langchain_core/load/load.py:363            Reviver.__init__(allowed_objects=None)
    -> LangChainPendingDeprecationWarning: "The default value of `allowed_objects`
       will change in a future version."

langgraph constructs that Reviver as a module-level constant while importing
`langgraph.graph`, and it never passes `allowed_objects` (the name does not appear
anywhere in the package), so there is no call site of ours to fix. The warning is
informational only: the current behaviour is still `allowed_objects="core"`.
Revisit this filter when langgraph starts passing an explicit value.

This package __init__ is imported before any `free_agent.*` submodule, so the filter is in
place before `free_agent.agent.graph` imports langgraph.
"""

import warnings

from langchain_core._api.deprecation import LangChainPendingDeprecationWarning

warnings.filterwarnings("ignore", category=LangChainPendingDeprecationWarning)
