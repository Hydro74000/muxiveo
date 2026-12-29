# Parité GUI ↔ CLI

Chaque action de l'interface et son équivalent headless : commande CLI, opération de la
couche de service (`call <opération>`) et lot du plan de parité qui l'apporte.

État : ✅ disponible · 🟡 partiel · ⏳ prévu (lot) · ⛔ exclu (motif indiqué)

Opérations publiées : toutes les commandes existantes du CLI, plus l'encodage (`media.run` avec bloc
`encode`), `system.capabilities`, l'extraction `media.extract`, la correction HDR `hdr.patch`, les calibrations `calibration.*`, `sync.waveform`, `subtitle.cues` et `sync.subtitle_compare` (voir `Muxiveo-cli operations`).

## Tableau de bord

| Action GUI | CLI | Opération | État |
|---|---|---|---|
| Version, recherche de mise à jour | `version [--check]` | `system.version` | ✅ |
| Outils détectés et leurs chemins | `tools` | `system.tools` | ✅ |
| Encodeurs logiciels / matériels, presets, Vulkan, NVOF, TensorRT | `capabilities` | `system.capabilities` | ✅ |
| Nettoyage du dossier de travail au démarrage | `workdir list\|clean [--dry-run]` | `workdir.list/clean` | ✅ |

## Conteneur (remux)

| Action GUI | CLI | Opération | État |
|---|---|---|---|
| Ajouter / ordonner les sources, choisir les pistes | `remux`, `run --config` | `media.run` | ✅ |
| Langue, titre, drapeaux, ordre des pistes | job JSON (`tracks`, `track_order`) | `media.run` | ✅ |
| Variantes audio (piste convertie ajoutée) | job JSON (`audio_variants`) | `media.run` | ✅ |
| Chapitres : source, édition, import | job JSON (`chapters`) | `media.run` | ✅ |
| Pièces jointes de la source, ajout de fichiers | job JSON (`attachments`, `extra_attachments`) | `media.run` | ✅ |
| Balises globales, titre du fichier | job JSON (`tags`, `file_title`) | `media.run` | ✅ |
| Fiche TMDB : recherche avec choix du résultat | `tmdb search` puis `--tmdb-id` | `tmdb.search` | ✅ |
| Fiche TMDB : détails, couverture | `tmdb details`, `--auto-tmdb`, `--tmdb-id` | `tmdb.details` | ✅ |
| Nom de sortie (gabarit, tag de groupe) | `--output-template` | `media.run` | ✅ |
| Profil décisionnel : appliquer | `--profile`, `profile apply\|batch` | `profile.apply/batch` | ✅ |
| Profil décisionnel : capturer depuis l'état courant | `profile capture [--save]` | `profile.capture` | ✅ |
| Éditeur de profil : enregistrer un profil modifié | `profile save FICHIER` (validé) | `profile.save` | ✅ (édition du JSON hors de l'interface) |
| Profils enregistrés : lister, supprimer | `profile list\|show\|delete` | `profile.list/show/delete` | ✅ |
| Exporter le job (« Exporter JSON CLI », exact-job) | `--export-workflow` | `media.run` (`export_workflow`) | ✅ |
| Playlist Blu-ray : choisir parmi les titres | `bluray-titles DISQUE`, puis source `…/BDMV/PLAYLIST/0NNNN.mpls` | `media.bluray_titles` | ✅ |
| Retirer les sous-titres EIA-608/708 embarqués | `--remove-closed-captions` | `media.run` | ✅ |
| Forcés / SDH automatiques | `--auto-forced-subs`, `--auto-sdh` | `media.run` | ✅ |
| Backend de muxage | `--mux-backend` | `media.run` | ✅ |
| Aperçu de la commande | `preview` | `media.preview` | ✅ |
| Extraire une piste (sous-titre, audio, vidéo ; flux élémentaire ou Matroska) | `extract --track` | `media.extract` | ✅ |
| Extraire une couche Dolby Vision (EL FEL/MEL, BL d'un profil 7), le RPU ou le HDR10+ | `extract --track v:0 --layer el\|bl\|rpu\|hdr10plus` | `media.extract` | ✅ |
| Extraire une pièce jointe (clic droit dans Pièces jointes) | `extract --attachment N\|NOM` | `media.extract` | ✅ |
| Extraire une piste image (PGS, VobSub) en SRT par OCR (clic droit : « Extraire en SRT (OCR)… », grisé sans extension ou sans modèle pour la langue) | `extract --track s:N --subtitle-convert srt` | `media.extract` (`subtitle_convert`) | ✅ |
| Convertir un sous-titre image (PGS, VobSub) en SRT par OCR à la sortie du remux ou de l'encodage (clic droit : « Convertir en SRT par OCR à la sortie », grisé sans extension ou sans modèle ; recalé comme l'image) | job JSON (`tracks[].subtitle_convert: "srt"`), `remux`, `run`, `encode` | `media.run` | ✅ |
| Relire la conversion OCR d'une piste image (éditeur des répliques, filtre « à relire » : image au-dessus de son texte, correction de toutes ses apparitions ; corrections gardées dans la session) | job JSON (`tracks[].subtitle_corrections`), `extract --ocr-corrections FICHIER.json` | `media.run`, `media.extract` (`items[].ocr_corrections`) | ✅ |
| Retoucher les répliques d'un sous-titre (« Éditer les répliques… » du Conteneur et du Synchro Studio, page « Sous-titres Studio », bords des répliques sur la frise ; texte, horaires, scission, fusion, suppression ; piste texte ou image, retouches gardées dans la session) | job JSON (`tracks[].subtitle_edits`), `extract --subtitle-edits FICHIER.json` | `media.run`, `media.extract` (`items[].subtitle_edits`) | ✅ |
| Sous-titres Studio : exporter les répliques prévues dans un fichier | `extract --track s:N --subtitle-edits FICHIER.json` | `media.extract` (`items[].subtitle_edits`) | ✅ |
| Sous-titres Studio : aperçu de la réplique sur la vidéo | — | — | ⛔ lecture locale |
| Tout extraire d'une source | `extract --all` | `media.extract` (`all`) | ✅ CLI seul |
| Inspecter le HDR d'une piste | `inspect --hdr` | `hdr.inspect` | ✅ |
| Synchronisation automatique / approfondie d'une source | `--auto-sync` (source 1), `--auto-sync-all`, `sources[i].sync.mode quick\|deep` | `media.run` | ✅ |
| Synchroniser une piste de sous-titres (clic droit, Synchro Studio : appariement réplique par réplique, PGS / VobSub compris) | `sync-scan --type subtitle` (sélecteurs omis : sous-titres éligibles, texte d'abord ; `subtitle_match` en mode `events`) | `sync.scan` | ✅ |
| Références de synchro en chaîne (source synchronisée sur une autre source) | job JSON `sources[i].sync` (boucle refusée) | `media.run` | ✅ |
| Synchro propre à une piste, décalage manuel | job JSON (`tracks[].sync`, `time_shift_ms`) | `media.run` | ✅ |
| Synchro Studio : coupes, silences, jonctions, décalage depuis un segment | `calibration edit` (+ `show`, `compose`, `invert`) | `calibration.*` | ✅ |
| Synchro Studio : cadence (méthode audio, résolution) | `--cadence-method` ; `calibration edit --cadence-method --resolve-cadence` | `media.run`, `calibration.edit` | ✅ |
| Synchro Studio : forme d'onde | `sync-waveform` | `sync.waveform` | ✅ (données pour un client graphique) |
| Synchro Studio : répliques d'une piste de sous-titres (texte, états d'écran PGS / VobSub, texte OCR) | `subtitle-cues` (`--ocr`) | `subtitle.cues` (`ocr`) | ✅ (données pour un client graphique) |
| Synchro Studio : appariement des sous-titres image par leur texte reconnu (extension OCR, réglage `[plugins] ocr_enabled`) | `sync-scan`, `sync-subtitle-compare` (`--no-ocr`) | `sync.scan`, `sync.subtitle_compare` (`ocr`) | ✅ |
| Synchro Studio : images des répliques PGS / VobSub (vignettes, comparaison) | `subtitle-cues --images` | `subtitle.export_images` | ✅ (PNG RGBA pour un client graphique) |
| Synchro Studio : « Synchro sous-titres » (mesure libre), couples sous la synchro éditée (« Réapparier ») | `sync-subtitle-compare` (`--calibration`, `--reference-calibration`) | `sync.subtitle_compare` | ✅ |
| Synchro Studio : pré-écoute | — | — | ⛔ lecture audio locale |
| « Synchro à valider » | `--reject-coherent-sync` (refus), avertissement sinon | `media.run` | ✅ décision explicite |

## Encodage

| Action GUI | CLI | Opération | État |
|---|---|---|---|
| Codec, mode de débit, qualité, débit, taille cible, 2 passes | bloc `encode`, `--video-codec`, `--crf`… | `media.run` | ✅ |
| Préréglage de l'encodeur, paramètres libres | `--encoder-preset`, `--video-set extra_params=…` | `media.run` | ✅ |
| Profondeur Auto / 8 / 10 bits | `--bit-depth` | `media.run` | ✅ |
| Recadrage (manuel, détection automatique), redimensionnement | `--crop auto\|…`, `--resize` | `media.run` | ✅ |
| Désentrelacement, NLMeans | `--deinterlace`, `--denoise nlmeans` | `media.run` | ✅ |
| Débruitage MVO-R2 (niveau, mode, animation, netteté) | `--denoise mvo-r2`, `--video-set restoration.*` | `media.run` | ✅ |
| Netteté (auto, légère, moyenne, forte) | `--sharpness`, `--video-set sharpness.*` | `media.run` | ✅ |
| Option « Améliorer l'image » | `--enhance [on\|off]`, `--video-set enhance=true` | `media.run` | ✅ |
| Option « Améliorer les visages » | `--enhance-faces [on\|off]`, `--video-set enhance_faces=true` | `media.run` | ✅ |
| Interpolation MVO-RIFE (facteur, cadence, préréglage, mode) | `--interpolate`, `--interpolation-preset` | `media.run` | ✅ |
| Tone mapping | `--tonemap` | `media.run` | ✅ |
| HDR10 statique (source, saisie, estimation rapide / précise) | bloc `encode.static_hdr` | `media.run` | ✅ |
| Dolby Vision (copie, profil), HDR10+ | `--dv`, `--hdr10plus` | `media.run` | ✅ |
| Intégrer la couche FEL (précision, périphérique, HDR10+ recalculé) | `--bake-fel`, `--video-set fel.*` | `media.run` | ✅ |
| Pistes audio : codec, débit, cœur TrueHD | `--audio-codec`, bloc `encode.audio` | `media.run` | ✅ |
| Appliquer à toutes les pistes vidéo | `video.default` du bloc `encode` | `media.run` | ✅ |
| Alignement Dolby Vision NVENC (recadrage proposé) | `accept_dovi_nvenc_crop` | `media.run` | ✅ |
| Lancer l'encodage, progression | `run`, `remux`, `encode` | `media.run` | ✅ |
| Conserver les fichiers temporaires après un échec | option dédiée | `media.run` | ✅ |
| Aperçu image / vidéo | `encode --preview-image\|--preview-video` | `encode.preview_capture` | ✅ |
| Aperçu / copie de la commande | `preview` | `media.preview` | ✅ |
| Profils d'encodage : charger, enregistrer, supprimer, importer, exporter | `--encode-preset`, `encode-preset …` | `encode_preset.*` | ✅ |
| Analyser l'apport du FEL | `inspect --hdr-fel` | `hdr.inspect` | ✅ |

## Hybrid Studio

| Action GUI | CLI | Opération | État |
|---|---|---|---|
| Référence + donneur (paire ou saison) | `hybrid --ref/--donor`, `--ref-dir/--donor-dir` (moteur du Studio) | `hybrid.run` | ✅ |
| Plusieurs donneurs, rôles (audio seul, sous-titres seuls) | `--source RÔLE=CHEMIN` | `hybrid.plan/run` | ✅ |
| Mode de correspondance (épisodes, titres, ordre, manuel) | `--matching`, `--pair` | `hybrid.plan` | ✅ |
| Modèle de l'épisode témoin (pistes à conserver) ; « Exporter / Importer la recette… » | `--recipe`, `--save-recipe` | `hybrid.plan` | ✅ |
| Langues conservées, synchro, décalage manuel, tag | `--keep-master-audio`, `--donor-*-langs`, `--exclude-langs`, `--sync`, `--shift-ms`, `--tag` | `hybrid.plan` | ✅ |
| Préparer / recalibrer un élément, corrections par épisode | `hybrid --plan --export-jobs` puis `run` / `batch` | `hybrid.plan` | ✅ |
| Sauvegarder les workflows | `--export-workflow` | `hybrid.plan` | ✅ commande |
| Pré-écoute | — | — | ⛔ lecture audio locale |
| Encoder chaque épisode | options d'encodage, bloc `encode` | `hybrid.run` | ✅ |

## HDR Studio

| Action GUI | CLI | Opération | État |
|---|---|---|---|
| Vue d'ensemble, contrôles, métadonnées dynamiques | `inspect --hdr static\|dynamic` | `hdr.inspect` | ✅ |
| Mesure rapide / complète | `inspect --hdr measure [--hdr-fast]` | `hdr.inspect` | ✅ |
| Comparer deux pistes | `inspect --hdr-compare` | `hdr.inspect` | ✅ |
| Exporter le rapport | `--hdr-report` | `hdr.inspect` | ✅ |
| Luminance : modèle de TV, pic de l'écran, simulation | `inspect --hdr … --hdr-advice --hdr-tv-model --hdr-display-peak` | `hdr.inspect` (`advice`) | ✅ |
| Valeurs proposées (MaxCLL / MaxFALL, écran de mastering) | `--hdr-advice` (`advice.suggested`) ; `hdr-patch --light-levels suggested --mdcv suggested` | `hdr.inspect`, `hdr.patch` | ✅ |
| Réalignement d'après la mesure (propositions, « Reporter les propositions cochées ») | `--hdr-advice` (`advice.realignment`) ; `hdr-patch --realign` | `hdr.inspect`, `hdr.patch` | ✅ |
| Édition : HDR10 statique, MDCV, RPU (L5, L6, L11, écran, CMv4), HDR10+, « Garder identiques » | `hdr-patch` | `hdr.patch` | ✅ |
| FEL Analyzer, test de survie | `inspect --hdr-fel [--hdr-fel-survival]` | `hdr.inspect` | ✅ |
| Moments FEL : comparaison avant / après | `--hdr-fel-moments DIR [--hdr-fel-exposure EV]` (PNG sans FEL, avec FEL, écart) | `hdr.inspect` | ✅ (images fixes ; zoom / trait à glisser : ⛔ rendu interactif) |
| Appliquer les valeurs au panneau Encodage | bloc `encode.static_hdr` | — | ⛔ lien entre panneaux (équivalent : saisir les valeurs) |

## Paramètres, extensions, mises à jour

| Action GUI | CLI | Opération | État |
|---|---|---|---|
| Lire / modifier un réglage, recharger `config.ini` | `config path\|show\|get\|set\|unset\|reset` (provenance affichée) | `config.*` | ✅ |
| Thème, échelle, langue de l'interface | `config set ui.*` | `config.set` | ✅ |
| Extensions MVO-RIFE, TensorRT, FEL, OCR : installer, mettre à jour, supprimer (OCR : licences et notices affichées) | `plugins install\|update\|remove`, `plugins list` | `plugins.*` | ✅ |
| Réglages des extensions (TensorRT, mise à jour automatique, OCR des sous-titres image) | `config set plugins.*` | `config.set` | ✅ |
| NVEncC : installer, mettre à jour, supprimer | `nvencc status\|install\|update\|remove` | `nvencc.*` | ✅ |
| Installer une mise à jour de Muxiveo | `version --install --yes [--channel]` | `app.update_install` | ✅ (sans relance de l'interface) |

## Hors périmètre

| Fonction | Motif |
|---|---|
| Merge DoVi / HDR10+ | exclu du plan de parité |
| Thème, disposition, journal à l'écran, glisser-déposer | interface graphique uniquement |
| Pré-écoute audio (Hybrid Studio, Synchro Studio) | lecture audio locale |
| Synchro Studio : ignorer un couple de répliques (écarté du bilan, de « Réapparier » et des mesures suivantes) | choix fait à l'écran, gardé pour la session seulement |
