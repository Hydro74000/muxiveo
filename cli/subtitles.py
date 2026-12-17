"""Commandes ``subtitle-cues`` et ``sync-subtitle-compare`` (opérations ``subtitle.cues`` et
``sync.subtitle_compare``) : répliques d'une piste de sous-titres (texte, PGS, VobSub), comparaison de deux pistes."""

from __future__ import annotations

import argparse
import json
from typing import Any

from core.config import AppConfig
from core.jobs.constants import EXIT_OK
from core.service.context import CancelToken

from cli.constants import LOG_FORMATS
from cli.interrupts import interrupt_guard
from cli.logging import Logger
from cli.service_adapter import argv_documents, envelope, overrides_from_args, print_json, run_operation


def _add_runtime_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--ffmpeg", help="Chemin ffmpeg override.")
    parser.add_argument("--ffprobe", help="Chemin ffprobe override.")
    parser.add_argument("--log-format", choices=LOG_FORMATS, default="text")
    parser.add_argument("--verbose", action="store_true")


def add_subtitle_parsers(sub: Any) -> None:
    cues = sub.add_parser("subtitle-cues", help="Répliques d'une piste de sous-titres (texte, PGS, VobSub ; JSON).")
    cues.add_argument("-i", "--input", required=True, metavar="FICHIER",
                      help="Fichier de sous-titres (SRT, WebVTT, ASS, .sup, .idx) ou média qui en contient.")
    cues.add_argument("--stream", default=None,
                      help="Flux : spécificateur FFmpeg (« 0:s:1 ») ; omis : premier sous-titre texte, sinon premier "
                           "PGS / VobSub (avec --images : premier PGS / VobSub).")
    cues.add_argument("--images", metavar="DOSSIER", default=None,
                      help="PGS / VobSub : écrire l'image de chaque état d'écran en PNG (RGBA) dans ce dossier.")
    cues.add_argument("--force", action="store_true", help="Avec --images : remplacer des PNG déjà présents.")
    cues.add_argument("--ocr", action="store_true",
                      help="PGS / VobSub : texte reconnu par l'extension OCR (sinon texte null).")
    _add_runtime_options(cues)
    cues.set_defaults(func=cmd_subtitle_cues)

    compare = sub.add_parser("sync-subtitle-compare",
                             help="Comparer deux pistes de sous-titres (mesure libre ou sous une calibration).")
    compare.add_argument("--ref", required=True, help="Fichier de référence.")
    compare.add_argument("--target", required=True, help="Fichier à caler.")
    compare.add_argument("--stream-ref", default=None,
                         help="Sous-titre de référence (spécificateur FFmpeg) ; omis : sous-titre de la langue de la "
                              "cible (de sa nature d'abord : texte ou image), sinon le premier.")
    compare.add_argument("--stream-target", default=None,
                         help="Sous-titre à caler (spécificateur FFmpeg) ; omis : premier sous-titre texte, sinon "
                              "premier PGS / VobSub.")
    compare.add_argument("--calibration", metavar="FICHIER",
                         help="Position de la cible (calibration JSON) : couples cherchés sous elle, sans mesure.")
    compare.add_argument("--reference-calibration", metavar="FICHIER",
                         help="Position de la référence (calibration JSON, mode absolu) ; avec --calibration.")
    compare.add_argument("--no-detect-cuts", dest="detect_cuts", action="store_false",
                         help="Mesure libre : un seul décalage, sans coupure.")
    compare.add_argument("--cadence", choices=("video", "candidate", "off", "explicit"), default=None,
                         help="Mesure libre : conversion des vidéos prioritaire (video), simple candidate, refusée "
                              "(off) ou imposée (explicit, avec --cadence-fps) ; défaut : réglage [sync].")
    compare.add_argument("--cadence-fps", nargs=2, metavar=("REF", "CIBLE"),
                         help="Cadences de la conversion imposée (ex. 24000/1001 25).")
    compare.add_argument("--cadence-method", choices=("auto", "atempo", "asetrate"), default=None,
                         help="Méthode audio posée sur une cadence mesurée ; défaut : réglage [sync].")
    compare.add_argument("--reference-language", help="Langue de la référence (défaut : celle de la piste).")
    compare.add_argument("--target-language", help="Langue de la cible (défaut : celle de la piste).")
    compare.add_argument("--no-ocr", action="store_true",
                         help="Sous-titres image appariés par empreinte, sans le texte de l'extension OCR.")
    _add_runtime_options(compare)
    compare.set_defaults(func=cmd_sync_subtitle_compare)


def _print_result(args: argparse.Namespace, name: str, result: Any, ctx: Any) -> int:
    if args.log_format == "events":
        print_json(envelope(name, ctx.events.job, result=result))
    else:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    return EXIT_OK


def build_cues_request(args: argparse.Namespace) -> dict[str, Any]:
    request: dict[str, Any] = {"input": args.input}
    if args.stream is not None:
        request["stream"] = str(args.stream)
    if getattr(args, "ocr", False):
        request["ocr"] = "auto"
    return request


def build_compare_request(args: argparse.Namespace) -> dict[str, Any]:
    request: dict[str, Any] = {"ref": args.ref, "target": args.target, "detect_cuts": bool(args.detect_cuts)}
    # Sélecteur absent ≠ explicite : omis, le service choisit.
    for key in ("stream_ref", "stream_target", "cadence", "cadence_method", "reference_language", "target_language"):
        if getattr(args, key, None) is not None:
            request[key] = str(getattr(args, key))
    if args.cadence_fps is not None:
        request["cadence_reference_fps"], request["cadence_target_fps"] = (str(value) for value in args.cadence_fps)
    # Calibration donnée, même vide : transmise au contrôle du service (jamais une mesure libre à la place).
    for key in ("calibration", "reference_calibration"):
        if getattr(args, key, None) is not None:
            request[key] = {"file": getattr(args, key)}
    if getattr(args, "no_ocr", False):
        request["ocr"] = "off"
    return request


def build_export_request(args: argparse.Namespace) -> dict[str, Any]:
    request = build_cues_request(args)
    request.pop("ocr", None)  # images seules
    request.update({"output_dir": args.images, "force": bool(args.force)})
    return request


def cmd_subtitle_cues(args: argparse.Namespace, config: AppConfig, logger: Logger) -> int:
    """``subtitle-cues`` (``subtitle.cues``) ; avec ``--images`` : ``subtitle.export_images``."""
    name, request = (("subtitle.export_images", build_export_request(args)) if args.images is not None
                     else ("subtitle.cues", build_cues_request(args)))
    with interrupt_guard(CancelToken()) as cancel:
        result, ctx = run_operation(name, request, config=config, logger=logger, overrides=overrides_from_args(args),
                                    cancel=cancel, documents=argv_documents(args))
    return _print_result(args, name, result, ctx)


def cmd_sync_subtitle_compare(args: argparse.Namespace, config: AppConfig, logger: Logger) -> int:
    with interrupt_guard(CancelToken()) as cancel:
        result, ctx = run_operation("sync.subtitle_compare", build_compare_request(args), config=config,
                                    logger=logger, overrides=overrides_from_args(args), cancel=cancel,
                                    documents=argv_documents(args))
    return _print_result(args, "sync.subtitle_compare", result, ctx)
