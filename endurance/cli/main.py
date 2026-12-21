"""Console entry point for the `endurance` command. Commands are added in later phases."""

import typer

from endurance import __version__

app = typer.Typer(name="endurance", no_args_is_help=True, add_completion=False)


@app.callback()
def main() -> None:
    """Endurance: secure, optimize and verify software systems."""


@app.command()
def version() -> None:
    """Print the installed Endurance version."""
    typer.echo(__version__)
