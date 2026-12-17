"""Constantes des jobs : codes de sortie historiques et énumérations du contrat JSON."""

from __future__ import annotations


EXIT_OK = 0
EXIT_ARGS = 2
EXIT_VALIDATION = 3
EXIT_TOOL = 4
EXIT_EXISTS = 5
EXIT_WORKFLOW = 6
EXIT_PARTIAL = 7
EXIT_UPDATE_AVAILABLE = 8


TRACK_TYPES = {"video", "audio", "subtitle"}
FLAG_NAMES = (
    "enabled",
    "default",
    "forced",
    "hearing_impaired",
    "visual_impaired",
    "original",
    "commentary",
)

# Énumérations du contrat de job : source unique du schéma public (schema.py)
# et du validateur structurel (contract.py).
SYNC_MODES = ("physical", "container")
SYNC_SUBTITLE_MODES = ("mirror", "none")
SYNC_REWRITE_MODES = ("", "offset")
#: Synchro propre d'une piste (``TrackEntry.sync_own``) : aucune, mesure / studio / saisie, protection automatique.
SYNC_OWN_VALUES = ("", "user", "protected")
#: Conversion d'un sous-titre image à la sortie (``TrackEntry.subtitle_convert``) : aucune, SRT par OCR.
SUBTITLE_CONVERT_VALUES = ("", "srt")
MUX_BACKEND_CHOICES = ("auto", "native", "ffmpeg")
TMDB_KINDS = ("all", "movie", "tv")

#: Seule source de couverture acceptée dans un job (celle que produit l'interface).
TMDB_IMAGE_URL_PREFIX = "https://image.tmdb.org/"
