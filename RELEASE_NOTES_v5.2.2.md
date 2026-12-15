# Notes de version / Release Notes — Muxiveo v5.2.2

* [Français](#version-française)
* [English](#english-version)

---

<a name="version-française"></a>
# Version Française

*Modifications depuis la version v5.2.1.*

---

## Nouveautés

### Synchronisation des sous-titres réplique par réplique

* **Appariement des répliques partout.** Deux sous-titres texte (SRT, ASS, WebVTT) ne sont plus calés par une simple corrélation de créneaux : Muxiveo compare les répliques une à une (texte normalisé, mise en page, durée), y compris d'une langue à l'autre. L'écart de cadence (PAL 25 i/s ↔ cinéma 23,976 i/s) est retrouvé sans métadonnées vidéo, les coupures et les décalages locaux sont localisés, et une coupure qu'aucun intervalle libre ne permet de placer sans retirer de réplique est signalée « à relire ». La même mesure sert dans le Synchro Studio, au clic droit d'une piste du Conteneur, dans le Hybrid Studio et en ligne de commande (`sync-scan`, `--auto-sync-all`, synchro des sources d'un job). L'ancienne corrélation reste le repli quand trop peu de répliques s'apparient.
* **Lecture native des répliques.** Les sous-titres texte d'un MKV sont lus directement (index des Cues, sinon parcours des blocs), ceux d'un fichier SRT / ASS / VTT par leur parseur, sans lancer FFmpeg ; le repli FFmpeg reste utilisé pour les autres conteneurs et les pistes compressées.
* **Une mesure sur un sous-titre ne déplace que des sous-titres.** Dans les jobs et le Hybrid Studio, un donneur mesuré par ses sous-titres reçoit une synchro propre pour ses sous-titres texte, quel que soit le réglage de suivi de la synchro audio ; ses sous-titres image (PGS, VobSub) reçoivent un décalage simple si la mesure est constante, sinon restent à leur place avec un avertissement (recalage des images prévu dans une prochaine version). Une synchro réglée à la main n'est jamais écrasée par une mesure automatique ; elle est conservée à l'export et au réimport d'un job exact (marqueur `sync_own`).
* **Synchro Studio, mode sous-titres.** Quand la cible et la référence sont des sous-titres texte, le studio montre les répliques sur une frise (référence au-dessus, cible en dessous, liens colorés selon l'écart), un tableau des correspondances (écarts de début et de fin, score, filtres « Écarts > 1 image » et « Non appariées », « Écart suivant ») et la comparaison des deux textes du couple choisi, différences surlignées. Ouvrir le studio ou « Réapparier » ne modifie jamais la synchro ; « Synchro sous-titres » mesure et applique. Le double-clic sur un couple aligne son segment sur la réplique, le clic droit propose aussi « Ignorer ce couple » (exclu des mesures suivantes de la session). Le bilan compte les répliques que la sortie placera autrement que la vue (coupures de la référence, synchro de la source).
* **Écoute de la sortie prévue.** Le bouton « Écouter » du studio rend la piste audio choisie (toutes les pistes chargées, la dernière retenue par cible) telle qu'elle sera dans le fichier de sortie : décalage, coupures, silences, cadence, route de muxage (natif ou FFmpeg, mode physique ou conteneur, coupe par copie des pistes DTS / TrueHD). Extraits de 15, 30 ou 60 s rendus sans décoder le film depuis le début, répliques de la référence et de la cible affichées pendant la lecture, tête de lecture sur la frise. Une synchro que le lancement refuserait (par exemple des coupures avec la réécriture désactivée) est signalée : l'extrait est alors un aperçu indicatif. Sans Qt Multimedia, la lecture passe par ffplay et l'instant affiché est approximatif.
* **Ligne de commande et API.** Nouvelles commandes `subtitle-cues` (répliques d'une piste, opération `subtitle.cues`) et `sync-subtitle-compare` (couples sous une calibration donnée ou mesure libre, opération `sync.subtitle_compare`). `sync-scan --type subtitle` choisit d'office la cible (premier sous-titre texte) et la référence (sous-titre texte de la langue de la cible si possible, sinon le premier audio pour une mesure acoustique). La calibration reste écrite seule (sortie standard, `--output-json`) ; le résultat de l'opération `sync.scan` (API, `--log-format events`) ajoute le bilan `subtitle_match` (méthode, couples, écart médian, jonctions à relire, confiance mesurée).

## Correctifs

* **Muxage FFmpeg : piste audio copiée et avancée commencée à l'instant demandé.** Les paquets antérieurs à la coupe étaient empilés au début de la piste au lieu d'être retirés.
* **Hybrid Studio en mode conteneur : réglages de réécriture de synchro appliqués aux épisodes.** Les épisodes étaient préparés avec les réglages par défaut (réécriture, réécriture audio avancée, débits) au lieu de ceux de la configuration.
* **Synchro Studio : en-tête traduit.** La confiance et les pistes de l'en-tête restaient en français dans les autres langues.

---
---

<a name="english-version"></a>
# English Version

*Changes since v5.2.1.*

---

## New Features

### Cue-by-cue subtitle synchronization

* **Cue matching everywhere.** Two text subtitles (SRT, ASS, WebVTT) are no longer aligned by a plain correlation of time slots: Muxiveo compares cues one by one (normalized text, layout, duration), even across languages. Cadence differences (PAL 25 fps ↔ cinema 23.976 fps) are found without video metadata, cuts and local offsets are located, and a cut that no free interval can place without dropping a cue is flagged "to review". The same measurement is used in Sync Studio, from the Container track context menu, in Hybrid Studio and on the command line (`sync-scan`, `--auto-sync-all`, job source sync). The former correlation remains the fallback when too few cues match.
* **Native cue reading.** Text subtitles in an MKV are read directly (Cues index, otherwise a block scan), SRT / ASS / VTT files through their parser, without starting FFmpeg; the FFmpeg fallback is kept for other containers and compressed tracks.
* **A subtitle measurement only moves subtitles.** In jobs and Hybrid Studio, a donor measured through its subtitles gets its own sync for its text subtitles, whatever the audio-follow setting; its image subtitles (PGS, VobSub) get a plain offset when the measurement is constant, otherwise keep their place with a warning (image retiming is planned for a later release). A sync set by hand is never overwritten by an automatic measurement; it is kept when an exact job is exported and imported again (`sync_own` marker).
* **Sync Studio subtitle mode.** When the target and the reference are text subtitles, the studio shows the cues on a timeline (reference above, target below, links colored by gap), a matches table (start and end gaps, score, "Gaps > 1 frame" and "Unmatched" filters, "Next gap") and a side-by-side comparison of the selected pair's texts, differences highlighted. Opening the studio or "Match again" never changes the sync; "Subtitle sync" measures and applies. Double-clicking a pair aligns its segment on the cue, and the context menu also offers "Ignore this pair" (excluded from the session's next measurements). The summary counts the cues that the output will place differently from the view (reference cuts, source sync).
* **Listening to the planned output.** The studio's "Listen" button renders the chosen audio track (any loaded track, the last one remembered per target) exactly as it will be in the output file: offset, cuts, silences, cadence, mux route (native or FFmpeg, physical or container mode, packet-level copy trim of DTS / TrueHD tracks). Excerpts of 15, 30 or 60 s are rendered without decoding the movie from the start, with the reference and target cues shown during playback and a playhead on the timeline. A sync that the launch would refuse (for example cuts with rewriting disabled) is reported, and the excerpt is then an indicative preview. Without Qt Multimedia, playback goes through ffplay and the displayed position is approximate.
* **Command line and API.** New `subtitle-cues` (cues of a track, `subtitle.cues` operation) and `sync-subtitle-compare` (pairs under a given calibration or a free measurement, `sync.subtitle_compare` operation) commands. `sync-scan --type subtitle` picks the target (first text subtitle) and the reference (a text subtitle in the target's language when possible, otherwise the first audio track for an acoustic measurement) by itself. The calibration is still written alone (standard output, `--output-json`); the result of the `sync.scan` operation (API, `--log-format events`) adds a `subtitle_match` summary (method, pairs, median gap, junctions to review, measured confidence).

## Fixes

* **FFmpeg muxing: a copied audio track moved earlier now starts at the requested instant.** Packets before the cut were piled up at the start of the track instead of being dropped.
* **Hybrid Studio in container mode: sync rewrite settings applied to episodes.** Episodes were prepared with the default settings (rewriting, advanced audio rewriting, bitrates) instead of those of the configuration.
* **Sync Studio: translated header.** The confidence and track labels of the header stayed in French in other languages.
