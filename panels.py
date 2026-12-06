"""Retired. The legacy Notes, Whiteboard, Speedrun and AI Assistant pages now live in tools/notes.py,
tools/whiteboard.py, tools/speedrun.py and tools/assistant.py. Their old SQLite tables (``notes``,
``splits``) are imported read-only by those tools. Nothing imports this module any more; it is kept so
older launch scripts that import it do not fail.
"""
