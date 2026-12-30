"""Choix matériel FEL par UUID, occupation du pipe et réservations concurrentes."""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
import threading
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from core.subprocess_utils import subprocess_text_kwargs

if TYPE_CHECKING:
    from core.workflows.encode.models import VideoEncodeSettings


@dataclass(frozen=True)
class FelDevice:
    uuid: str
    name: str
    vendor: int
    index: int
    kind: str
    memory_bytes: int
    # Double natif (shaderFloat64) : requis par les précisions exacte et standard.
    float64: bool = False


# Précision du rendu FEL : exact (Lent, double natif partout), standard (hybride borné),
# fast (float32). Le CPU calcule toujours en double.
FEL_PRECISIONS = ("exact", "standard", "fast")
PRECISION_LABELS = {"exact": "Lent", "standard": "Standard", "fast": "Rapide"}


def precision_choice(value: object) -> str:
    """Valeur inconnue ou absente : Lent (recommandé)."""
    text = str(value or "exact").lower().strip()
    return text if text in FEL_PRECISIONS else "exact"


def renders_precision(device: FelDevice, precision: str) -> bool:
    """Le GPU peut-il produire cette précision ? Exacte et standard exigent le double natif."""
    return precision == "fast" or device.float64


def suits_precision(device: FelDevice, precision: str) -> bool:
    """GPU retenu par le choix automatique ; en Lent, les iGPU sont écartés (double natif partout plus lent que
    le CPU sur iGPU, mesuré 2,1 i/s contre 8,1 i/s)."""
    return renders_precision(device, precision) and not (precision == "exact" and device.kind != "discrete")


@dataclass(frozen=True)
class DeviceLoad:
    # « busy » décrit le calcul ; NVENC/NVDEC sont des moteurs distincts.
    busy: float | None = None
    free_bytes: int | None = None
    cuda_index: int | None = None
    encoder_busy: float | None = None
    decoder_busy: float | None = None


def _percentage(value: str) -> float | None:
    try:
        result = float(value)
        return result if 0 <= result <= 100 else None
    except ValueError:
        return None


def device_choice(value: object) -> str:
    """Les profils conservent un UUID stable, jamais un index inter-API."""
    text = str(value or "auto").lower().strip()
    if text in {"auto", "cpu"} or re.fullmatch(r"[0-9a-f]{32}", text):
        return text
    return "auto"


def probe_load(devices: tuple[FelDevice, ...]) -> dict[str, DeviceLoad]:
    """Mesures facultatives : absence de télémétrie = charge inconnue."""
    loads: dict[str, DeviceLoad] = {}
    if any(d.vendor == 0x10DE for d in devices):
        try:
            # Arguments constants, aucun shell ; cet outil reste facultatif.
            result = subprocess.run(  # nosec B603
                ["nvidia-smi", "--query-gpu=index,uuid,utilization.gpu,utilization.encoder,utilization.decoder,memory.free", "--format=csv,noheader,nounits"],
                capture_output=True, check=False, timeout=2, **subprocess_text_kwargs(),
            )
            if result.returncode == 0:
                for line in result.stdout.splitlines():
                    fields = [v.strip() for v in line.split(",")]
                    if len(fields) != 6:
                        continue
                    index, uuid, busy, encoder, decoder, memory = fields
                    key = uuid.lower().removeprefix("gpu-").replace("-", "")
                    if not re.fullmatch(r"[0-9a-f]{32}", key):
                        continue
                    loads[key] = DeviceLoad(
                        _percentage(busy), int(memory) << 20 if memory.isdigit() else None,
                        int(index) if index.isdigit() else None,
                        _percentage(encoder), _percentage(decoder),
                    )
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    # Sans identité PCI, exiger une seule carte du constructeur des deux côtés.
    for vendor, prefix in ((0x1002, "0x1002"), (0x8086, "0x8086")):
        matching = [d for d in devices if d.vendor == vendor]
        if len(matching) != 1:
            continue
        nodes = []
        for node in Path("/sys/class/drm").glob("card[0-9]*/device"):
            try:
                if (node / "vendor").read_text().strip() == prefix:
                    nodes.append(node)
            except OSError:
                pass
        if len(nodes) != 1:
            continue
        node = nodes[0]
        busy = None
        free = None
        try:
            busy = _percentage((node / "gpu_busy_percent").read_text().strip())
        except OSError:
            pass
        # La VRAM dédiée de l'iGPU ne décrit pas son budget mémoire partagé.
        if matching[0].kind != "integrated":
            try:
                total = int((node / "mem_info_vram_total").read_text().strip())
                used = int((node / "mem_info_vram_used").read_text().strip())
                if 0 <= used <= total:
                    free = total-used
            except (OSError, ValueError):
                pass
        loads[matching[0].uuid] = DeviceLoad(busy, free)
    return loads


def pipeline_devices(video: VideoEncodeSettings, devices: tuple[FelDevice, ...],
                     loads: dict[str, DeviceLoad], commands: tuple[tuple[str, ...], ...] = ()) -> frozenset[str]:
    """Réserve les candidats possibles si l'outil aval choisit automatiquement."""
    occupied: set[str] = set()
    codec = video.codec.lower()
    vendor = (0x10DE if "nvenc" in codec else 0x8086 if "qsv" in codec else
              0x1002 if "amf" in codec else None)
    if vendor is not None:
        candidates = [d for d in devices if d.vendor == vendor]
        try:
            args = shlex.split(video.extra_params)
        except ValueError:
            args = []
        # Les commandes finales contiennent les choix matériels résolus par Muxiveo.
        if commands:
            args.extend(commands[-1])
        explicit = None
        for i, arg in enumerate(args):
            if arg in {"--device", "-gpu"} and i+1 < len(args) and args[i+1].isdigit():
                explicit = int(args[i+1])
            elif arg.startswith(("--device=", "-gpu=")) and arg.split("=", 1)[1].isdigit():
                explicit = int(arg.split("=", 1)[1])
        if vendor == 0x10DE and explicit is not None:
            mapped = [d for d in candidates if loads.get(d.uuid, DeviceLoad()).cuda_index == explicit]
            candidates = mapped or candidates
        occupied.update(d.uuid for d in candidates)
    elif "vaapi" in codec:
        occupied.update(d.uuid for d in devices if d.vendor in {0x8086, 0x1002})
    # Les indices Vulkan de FFmpeg/ncnn ne sont pas assimilés à ceux du plugin.
    # Sans identité confirmée, réserver leurs candidats évite une fausse certitude.
    if video.interpolation.is_active() or video.restoration.is_active() or video.sharpness.is_active():
        matched: set[str] = set()
        for stage in commands:
            if not stage or "rife" not in Path(stage[0]).stem.lower():
                continue
            try:
                # Moteur muxiveo-rife configuré, argv fixe, sans shell.
                # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
                result = subprocess.run(  # nosec B603
                    [stage[0], "--list-gpus"], capture_output=True, check=False,
                    timeout=5, **subprocess_text_kwargs(),
                )
                payload = json.loads(result.stdout) if result.returncode == 0 else {}
                if not isinstance(payload, dict) or not isinstance(payload.get("gpus", []), list):
                    continue
                index = video.interpolation.gpu
                if index < 0:
                    index = int(payload.get("default", -1))
                entry: dict[str, Any] = next((g for g in payload.get("gpus", [])
                                             if isinstance(g, dict) and g.get("index") == index), {})
                uuid = str(entry.get("uuid", "")).replace("-", "").lower()
                matched.update(d.uuid for d in devices if d.uuid == uuid)
                if not matched:
                    matched.update(d.uuid for d in devices if d.name == entry.get("name"))
            except (OSError, ValueError, TypeError, subprocess.SubprocessError):
                pass
        occupied.update(matched or (d.uuid for d in devices if d.kind == "discrete"))
    if video.nlmeans_vulkan or video.filters.nlmeans_enabled:
        occupied.update(d.uuid for d in devices if d.kind == "discrete")
    return frozenset(occupied)


_LOCK = threading.Lock()
_ACTIVE: Counter[str] = Counter()


def select_device(devices: tuple[FelDevice, ...], loads: dict[str, DeviceLoad],
                  occupied: frozenset[str], active: Counter[str], memory_needed: int = 0) -> FelDevice | None:
    """Dédié puis intégré ; départager les cartes d'une même classe par charge.

    Un iGPU libre ne suffit pas à justifier le déport : son débit FEL peut être
    inférieur au débit de la carte dédiée qui partage RIFE ou l'encodeur.
    """
    eligible = [d for d in devices if d.memory_bytes >= memory_needed and
                (loads.get(d.uuid, DeviceLoad()).free_bytes is None or
                 int(loads[d.uuid].free_bytes or 0) >= memory_needed)]
    return min(eligible, key=lambda d: (
        d.kind != "discrete",
        (loads.get(d.uuid, DeviceLoad()).busy or 0) >= 90,
        int(d.uuid in occupied) + active[d.uuid],
        loads.get(d.uuid, DeviceLoad()).busy if loads.get(d.uuid, DeviceLoad()).busy is not None else 50.,
        -d.memory_bytes, d.uuid,
    ), default=None)


def automatic_gpu_allowed(platform: str | None = None) -> bool:
    """macOS : GPU FEL proposé en choix manuel seulement, Auto sur CPU.

    Seuls les runners de CI macOS sont disponibles : aucun contenu FEL réel n'y valide
    le GPU (MoltenVK). Borne validée par l'utilisateur le 15/10/2026.
    """
    return (platform or sys.platform) != "darwin"


@dataclass
class FelDevicePlan:
    """Choix figé dès la première passe, réservation limitée à sa production."""
    choice: str = "auto"
    devices: tuple[FelDevice, ...] = ()
    video: VideoEncodeSettings | None = None
    log: Callable[[str, str], None] = lambda *_: None
    selected: str | None = None
    commands: tuple[tuple[str, ...], ...] = ()
    # Le plugin accepte-t-il les précisions exacte et standard sur GPU (capacité precision) ?
    precision_supported: bool = True
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def precision(self) -> str:
        return precision_choice(getattr(self.video, "fel_precision", "exact")) if self.video else "fast"

    def eligible(self, device: FelDevice, automatic: bool) -> bool:
        """GPU utilisable pour la précision demandée (``suits_precision`` en Auto)."""
        precision = self.precision
        if precision != "fast" and not self.precision_supported:
            return False
        return suits_precision(device, precision) if automatic else renders_precision(device, precision)

    def relaunch(self, *, lost: bool, cpu: bool = False) -> FelDevicePlan:
        """Plan de la reprise sans décodage GPU : même moteur de rendu, ou nouveau choix sans le GPU perdu.
        ``cpu`` : extension dont le décodage processeur exige un rendu processeur."""
        with self._lock:
            selected = self.selected
        plan = replace(self, _lock=threading.Lock())
        if cpu:
            plan.choice, plan.selected = "cpu", None
        elif lost:
            plan.choice, plan.selected = "auto", None
            plan.devices = tuple(d for d in self.devices if d.uuid != selected)
        return plan

    def acquire(self) -> tuple[str, Callable[[], None]]:
        with self._lock:
            loads = {}
            occupied: frozenset[str] = frozenset()
            if self.choice == "auto" and self.selected is None:
                # Les outils externes ne doivent jamais retenir le verrou global.
                loads = probe_load(self.devices)
                occupied = pipeline_devices(self.video, self.devices, loads, self.commands) if self.video else frozenset()
            downgraded = False
            with _LOCK:
                first = self.selected is None
                if first:
                    if self.choice == "auto" and not automatic_gpu_allowed():
                        self.selected = "cpu"
                    elif self.choice == "auto":
                        # Budget UHD ; les allocations natives vérifient les dimensions.
                        candidates = tuple(d for d in self.devices if self.eligible(d, True))
                        selected = select_device(candidates, loads, occupied, _ACTIVE, 768 << 20)
                        self.selected = selected.uuid if selected else "cpu"
                    else:
                        explicit = next((d for d in self.devices if d.uuid == self.choice), None)
                        # GPU incapable de la précision demandée : CPU, toujours en double.
                        downgraded = explicit is not None and not self.eligible(explicit, False)
                        self.selected = "cpu" if downgraded else self.choice
                key = self.selected
                assert key is not None
                if key != "cpu":
                    _ACTIVE[key] += 1
        released = False

        def release() -> None:
            nonlocal released
            with _LOCK:
                if not released and key != "cpu":
                    _ACTIVE[key] -= 1
                    if not _ACTIVE[key]:
                        del _ACTIVE[key]
                released = True

        if first:
            chosen = next((d for d in self.devices if d.uuid == key), None)
            label = chosen.name if chosen else key
            precision = self.precision
            rules = {"exact": "GPU dédié calculant en double, sinon CPU",
                     "standard": "GPU dédié puis iGPU calculant en double, sinon CPU",
                     "fast": "priorité GPU dédié > iGPU > CPU"}
            rule = ("" if self.choice != "auto" else f" ; {rules[precision]}" if automatic_gpu_allowed()
                    else " ; macOS : GPU en choix manuel uniquement")
            try:
                if downgraded:
                    requested = next((d.name for d in self.devices if d.uuid == self.choice), self.choice)
                    self.log("WARN", f"FEL — {requested} ne calcule pas en double précision : précision "
                                     f"{PRECISION_LABELS[precision]} impossible sur ce GPU, reconstruction sur CPU.")
                self.log("INFO", f"FEL — moteur choisi : {label} ({self.choice}{rule}) ; précision "
                                 f"{PRECISION_LABELS[precision]}.")
            except BaseException:
                release()
                raise
        return key, release
