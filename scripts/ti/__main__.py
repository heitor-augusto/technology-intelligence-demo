import argparse
import os
import sys
from pathlib import Path

from . import catalog, resumo
from .pipeline import Pipeline
from .triagem import decision_label


def publish_dry(pipeline):
    failed = False
    for url in pipeline.store.pending_dry():
        try:
            result = pipeline.process(url, reuse_text=True)
        except Exception as error:
            print(f"{url} — {error}", file=sys.stderr, flush=True)
            failed = True
            continue
        record = result["ficha"]
        outcome = "novo" if result["novo"] else "complemento"
        print(f"{record['id']}\t{record['nome_canonico']}\t{record['triagem']['decisao']}"
              f"\t{outcome}\t{len(result['citadas'])}", flush=True)
        pipeline.store.published_dry(url)
    return int(failed)


def main(argv=None, pipeline=None):
    parser = argparse.ArgumentParser(prog="python -m ti")
    commands = parser.add_subparsers(dest="command", required=True)
    process = commands.add_parser("processar", help="Triar uma tecnologia ou resumir um vídeo a partir de um link.")
    process.add_argument("url", metavar="URL")
    process.add_argument("--cookies", type=Path, metavar="ARQ", help="Arquivo Netscape de cookies para yt-dlp.")
    mode = process.add_mutually_exclusive_group()
    mode.add_argument("--seco", action="store_true", help="Guardar o resultado somente na pasta de trabalho.")
    mode.add_argument("--resumo", action="store_true", help="Resumir um vídeo em português na pasta de trabalho.")
    bot = commands.add_parser("bot", help="Receber links e imagens pelo Telegram.")
    bot.add_argument("--cookies", type=Path, metavar="ARQ", help="Arquivo Netscape de cookies para yt-dlp.")
    bot.add_argument("--esperar-ollama", action="store_true", help="Aguardar Ollama e iniciar o servidor se preciso.")
    commands.add_parser("publicar-secos", help="Publicar os links processados em modo seco.")
    opinion = commands.add_parser("parecer", help="Gravar um parecer em uma tecnologia catalogada.")
    opinion.add_argument("id", metavar="TI-XXXX")
    opinion.add_argument("--veredito", choices=catalog.VEREDICTS, required=True)
    opinion.add_argument("--texto", required=True)
    opinion.add_argument("--autor", default="Claude")
    args = parser.parse_args(argv)
    try:
        if args.command == "processar" and args.resumo:
            result = (resumo.resumir(args.url, args.cookies) if pipeline is None else
                      resumo.process_video(args.url, args.cookies, pipeline.root, pipeline.ollama))
            print(resumo.render(result), end="")
            return 0
        active_pipeline = pipeline if pipeline is not None else Pipeline()
        if args.command == "publicar-secos":
            return publish_dry(active_pipeline)
        if args.command == "parecer":
            record = catalog.save_opinion(active_pipeline.root, args.id, args.veredito, args.texto, args.autor)
            print(f"{record['id']} — parecer {record['parecer']['veredito']} gravado.")
            return 0
        if args.command == "bot":
            from .bot import run
            run(active_pipeline, args.cookies, wait_ollama=args.esperar_ollama)
            return 0
        result = active_pipeline.process(args.url, args.cookies, args.seco)
    except Exception as error:
        print(str(error), file=sys.stderr)
        return 1

    record = result["ficha"]
    triage = record["triagem"]
    decision = "Novo" if result["novo"] else "Complemento"
    message = [record["nome_canonico"], record["descricao"],
               f"{decision_label(triage['decisao'])}: {triage['motivo']} | {decision} {record['id']}"]
    for line in message:
        print(" ".join(line.split()))
    return 0


if __name__ == "__main__":
    # pythonw não fornece streams de console no Windows.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.exit(main())
