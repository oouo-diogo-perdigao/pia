"""Loaded only by explicitly scoped QA child processes; never install globally."""

from qa_transport import install_for_worker

install_for_worker()
