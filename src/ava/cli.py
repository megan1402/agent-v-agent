"""Command-line interface (skeleton; filled in by later phases)."""

import typer

app = typer.Typer(help="agent-v-agent: adversarial multi-agent code generation.", no_args_is_help=True)


@app.command("list")
def list_runs() -> None:
    """List runs."""
    typer.echo("no runs yet")


@app.command()
def version() -> None:
    """Print the version."""
    from ava import __version__

    typer.echo(__version__)
