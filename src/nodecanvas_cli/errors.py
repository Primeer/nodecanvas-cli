"""Expected failures that the CLI can report without a traceback."""


class NodeCanvasCliError(Exception):
    """Invalid input, unreadable project data, or a rejected operation."""
