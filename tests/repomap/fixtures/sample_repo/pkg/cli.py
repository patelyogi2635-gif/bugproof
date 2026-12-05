import click

from pkg.core import Signer


@click.command()
@click.argument("value")
def main(
    value: str,
    secret: str = "this default is deliberately very long so that the rendered signature has to be truncated by the repo map before it reaches a prompt, which keeps hostile defaults short",
) -> None:
    click.echo(Signer(secret).sign(value))
