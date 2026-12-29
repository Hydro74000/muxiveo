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
* **Lecture native des répliques.** Les sous-titres texte d'un MKV sont lus directement (index des Cues, sinon parcours des blocs), ceux d'un fichier SRT / ASS / VTT par leur parseur, sans lancer FFmpeg, pistes compressées (zlib, suppression d'en-tête) comprises ; le repli FFmpeg reste utilisé pour les autres conteneurs et les autres compressions.
* **Une mesure sur un sous-titre ne déplace que des sous-titres.** Dans les jobs et le Hybrid Studio, un donneur mesuré par ses sous-titres reçoit une synchro propre pour ses sous-titres texte, quel que soit le réglage de suivi de la synchro audio ; ses sous-titres image (PGS, VobSub) sont recalés avec eux (voir plus bas) ; seuls les autres sous-titres image (DVB…) reçoivent un décalage simple si la mesure est constante, sinon restent à leur place avec un avertissement. Une synchro réglée à la main sur une piste n'est écrasée ni par une mesure automatique ni par la mesure d'une piste voisine (seule une mesure lancée sur cette piste dans le studio la remplace) ; elle est conservée à l'export et au réimport d'un job exact (marqueur `sync_own`).
* **Synchro Studio, mode sous-titres.** Quand la cible et la référence sont des sous-titres texte, le studio montre les répliques sur une frise (référence au-dessus, cible en dessous, liens colorés selon l'écart), un tableau des correspondances (écarts de début et de fin, score, filtres « Écarts > 1 image » et « Non appariées », « Écart suivant ») et la comparaison des deux textes du couple choisi (différences surlignées entre répliques de même langue). Ouvrir le studio ou « Réapparier » ne modifie jamais la synchro ; « Synchro sous-titres » mesure et applique. Le double-clic sur un couple aligne son segment sur la réplique (les segments suivants suivent le même déplacement), le clic droit propose aussi « Ignorer ce couple » (exclu des mesures suivantes de la session) et « Rétablir les couples ignorés ». Le bilan compte les répliques que la sortie placera autrement que la vue (coupures de la référence, synchro de la source).
* **Écoute de la sortie prévue.** Le bouton « Écouter » du studio rend en stéréo la piste audio choisie (toutes les pistes chargées, la dernière choisie retenue par cible) à la place qu'elle aura dans le fichier de sortie : décalage, coupures, silences, cadence, route de muxage (natif ou FFmpeg, mode physique ou conteneur, coupe par copie des pistes DTS / TrueHD). Extraits de 15, 30 ou 60 s rendus sans décoder le film depuis le début, répliques de la référence et de la cible affichées pendant la lecture, tête de lecture sur la frise. L'extrait n'est qu'un aperçu indicatif, signalé, quand le lancement refuserait la synchro (par exemple des coupures en mode conteneur avec la réécriture désactivée), quand la piste n'est pas conservée dans la sortie ou quand la méthode de conversion de cadence reste à trancher (écoute en `atempo`). Sans Qt Multimedia, la lecture passe par ffplay et l'instant affiché est approximatif.
* **Ligne de commande et API.** Nouvelles commandes `subtitle-cues` (répliques d'une piste, opération `subtitle.cues`) et `sync-subtitle-compare` (couples sous une calibration donnée ou mesure libre, opération `sync.subtitle_compare`). `sync-scan --type subtitle` choisit d'office la cible (premier sous-titre éligible, texte d'abord) et la référence : sous-titre éligible de la langue de la cible, sinon premier éligible (appariement entre langues), de la nature de la cible d'abord (texte, PGS / VobSub), sinon premier audio (mesure acoustique). La calibration reste écrite seule (sortie standard, `--output-json`) ; pour une mesure sous-titre ↔ sous-titre, le résultat de l'opération `sync.scan` (API, `--log-format events`) ajoute le bilan `subtitle_match` (méthode, couples, écart médian, jonctions à relire, confiance mesurée, origine du rapport de cadence), absent pour une mesure acoustique.

### Sous-titres image (PGS, VobSub) et OCR

* **Lecture des sous-titres image.** Les PGS (MKV, `.sup`, M2TS, MP4) et VobSub (MKV, `.idx` / `.sub`, MP4) sont lus en états d'écran exacts (règles des décodeurs de FFmpeg, couleurs et changements de contraste compris), pistes compressées comprises, sous un plafond mémoire partagé (512 Mio).
* **Recalage natif des images.** Coupures, silences et cadence s'appliquent aux PGS et VobSub comme aux sous-titres texte, sur toutes les routes (remux conteneur ou physique, FFmpeg ou natif, encodage) : jeux d'images recopiés tels quels quand c'est possible, sinon régénérés ; `shift-subs` recale aussi un `.sup` ou une piste image.
* **Appariement des images.** Image ↔ image par empreinte, image ↔ texte par la mise en page ou le texte reconnu ; le Synchro Studio montre les vignettes, l'image à son échelle et, pendant l'écoute, un extrait vidéo avec l'image incrustée (tone mapping d'une source HDR).
* **Extension MVO-OCR.** Reconnaissance du texte des images (modèles PP-OCR sous ncnn et Tesseract, routage par langue, résumé des licences et lien vers les notices avant l'installation), page Extensions et `plugins install mvo-ocr`.
* **Conversion en SRT par OCR.** Clic droit d'une piste PGS / VobSub : « Extraire en SRT (OCR)… » ou « Convertir en SRT par OCR à la sortie » (remux et encodage ; une réplique par état d'écran, position haute en `{\an8}`, recalée comme l'image). CLI / API : `extract --subtitle-convert srt`, `tracks[].subtitle_convert`.
* **Relecture de la conversion.** Les répliques douteuses (caractère peu sûr) sont listées au journal, les images sans texte signalées ; toutes se corrigent dans Sous-titres Studio, sous leur image, une même image répétée d'un seul geste. Les corrections sont gardées dans la session et le job exact (`tracks[].subtitle_corrections`, `extract --ocr-corrections`).

### Sous-titres retouchés à la main

* **Répliques déplacées sur la frise.** Dans le Synchro Studio, une réplique se glisse avec toute la suite de la piste, ou seule entre ses voisines (« Déplacer : La suite / Cette réplique ») ; ses bords se saisissent pour l'allonger ou la raccourcir. Maj + glisser dessine une coupe, Ctrl + Maj + glisser un blanc, et leurs bords s'ajustent ensuite. Des aimants accrochent la réplique de référence (Alt les suspend), la frise annonce ce que le geste déplace, le son compris, et Ctrl+Z annule.
* **Sous-titres Studio.** Une page dédiée, « Éditer les répliques… » au clic droit d'une piste du Conteneur et un bouton du Synchro Studio ouvrent le même éditeur : liste des répliques telles que la sortie les contiendra, texte, horaires, position en haut de l'image, scission au curseur, fusion, suppression, recherche et remplacement, filtres (à relire, modifiées, supprimées), annulation. Toute piste texte (SRT, ASS, WebVTT) est éditable, style et réglages conservés ; une piste PGS / VobSub gardée en image accepte de nouveaux horaires et des suppressions.
* **Aperçu sur la vidéo.** L'éditeur montre la réplique sur l'image du film à l'instant prévu dans la sortie, puis lit un court extrait avec le son. Police et position restent indicatives : elles dépendent du lecteur.
* **Rien n'est perdu.** Le fichier d'origine n'est jamais modifié ; les retouches suivent la piste au remux et à l'encodage, sont gardées dans la session et le job exact, et s'exportent en fichier de sous-titres. CLI / API : `tracks[].subtitle_edits`, `extract --subtitle-edits`.

### Image plus nette : Netteté et interpolation plus fine

* **Fenêtre « Améliorations MVO-Film ».** Une case de la carte Filtres du panneau Encodage et sa fenêtre « Paramètres… » réunissent le traitement de l'image (« Améliorer l'image », réglages manuels du débruitage et de la netteté, ou aucun changement) et la fluidité (interpolation).
* **Netteté.** Nouveau réglage de cette fenêtre : Auto d'office avec l'interpolation (à décocher au besoin), désactivé sinon ; forces Légère, Moyenne et Forte au choix. Il accentue les contours et les textures de toutes les images, d'origine et interpolées, en dernier traitement ; le grain isolé et les aplats sont épargnés, sans halo ni dépassement des hautes lumières. CLI : `--sharpness off|auto|light|medium|strong`. Moteur vidéo MVO 1.16.0 requis.
* **Option « Améliorer l'image ».** Un seul choix pour une image nette, contrastée et sans grain : tout le grain est retiré, la trame des tissus et les traits fins sont gardés, puis les contours et le relief de toutes les images sont accentués, sans halo. Elle remplace le débruitage et la Netteté, dont les réglages reviennent quand on la quitte. CLI : `--enhance`. Moteur vidéo MVO 1.16.0 requis.
* **« Améliorer les visages ».** En complément de « Améliorer l'image », désactivée par défaut : les visages flous ou abîmés sont reconstruits discrètement, de façon stable d'une image à l'autre. Sans effet sur un film d'animation ; à éviter sur les films très anciens ou très dégradés. CLI : `--enhance-faces`. Moteur vidéo MVO 1.17.0 requis.
* **Carte graphique trop juste en mémoire.** Quand les réglages demandent plus de mémoire que la carte n'en a pour l'accélération TensorRT, Muxiveo revient de lui-même au calcul normal, avec la même qualité d'image, et l'annonce par un avertissement dans le panneau Encodage, au journal et en ligne de commande.
* **Interpolation Qualité et Ultra plus fine.** Nouveau modèle `rife-v4.15-mvo2` : le grain et le détail fin de la source sont mieux conservés sur les images créées, y compris en mode rapide. Avec un moteur antérieur, l'ancien modèle est utilisé et le journal le signale.
* **Ultra et mode rapide accélérés.** Ultra et le mode rapide de Qualité calculent nettement plus vite qu'avec le moteur 1.15, hors mouvements extrêmes, où le calcul reste fait sur les images entières pour ne perdre aucun objet.
* **Changements de plan mieux reconnus.** Deux plans sombres ou de même luminosité ne sont plus mélangés par l'interpolation : le moteur compare aussi la structure des images.

### Profondeur de couleur préservée d'un bout à l'autre

* **Un seul arrondi.** Quand débruitage, interpolation ou Netteté se suivent, le moteur les enchaîne en 16 bits et n'arrondit qu'à l'écriture.
* **Aucun passage en 8 bits au milieu d'une chaîne 10 bits.** Le tone mapping est écrit en 10 bits dès que la sortie ou le moteur vidéo le permet. NLMeans sur processeur, limité à 8 bits, n'est plus jamais choisi d'office sur une source de plus de 8 bits : sans GPU Vulkan utilisable, il faut le demander (« NLMeans processeur (8 bits) », CLI `nlmeans-cpu`).
* **Avertissements sur les saisies avancées.** Une réduction à 8 bits, une plage, une matrice ou un transfert contraires à l'image sont signalés, jamais refusés.

### Moins de copies, moins d'espace disque

* **Métadonnées insérées à l'assemblage final.** Dolby Vision, HDR10+ et HDR10 statique ne font plus réécrire la vidéo entière à chaque outil : ils sont préparés sur une copie réduite de quelques Mo, puis insérés en écrivant le fichier de sortie, chaque image étant contrôlée. Cela vaut pour l'encodage, la fusion Dolby Vision / HDR10+ et la correction de fichiers du HDR Studio.
* **Lecture directe de la source.** Les métadonnées d'un MP4, d'un TS ou d'une piste secondaire sont lues sans copier la vidéo sur le disque ; un Dolby Vision P7 est réencodé, ou copié en P8.1, sans fichier intermédiaire de la source.
* **Espace disque annoncé avant l'encodage.** La place nécessaire est calculée pour chaque disque : une écriture impossible est arrêtée avant de commencer, une simple estimation donne un avertissement, et un disque plein est désigné clairement.
* **Taille cible des encodeurs matériels en une seule passe.** L'encodage était fait deux fois.
* **Moins de mémoire vive avec le moteur vidéo**, environ 0,4 Go de moins en 4K.

### Interface en néerlandais

* L'interface, les messages et l'aide de la ligne de commande sont traduits en néerlandais. La langue se choisit dans Paramètres › Interface.

### HDR10+ Advanced identifié

* **Un marquage par piste.** Les fichiers qui portent du HDR10+ Advanced à côté du HDR10+ sont reconnus et affichés « HDR10+ Adv » dans les panneaux, les profils et les noms de sortie. Il reste tel quel en copie ; seul le HDR10+ est repris lors d'un réencodage.

## Correctifs

* **Muxage FFmpeg : piste audio copiée et avancée commencée à l'instant demandé.** Les paquets antérieurs à la coupe étaient empilés au début de la piste au lieu d'être retirés.
* **Hybrid Studio en mode conteneur : réglages de réécriture de synchro appliqués aux épisodes.** Les épisodes étaient préparés avec les réglages par défaut (réécriture, réécriture audio avancée, débits) au lieu de ceux de la configuration.
* **Synchro Studio : en-tête traduit.** La confiance et les pistes de l'en-tête restaient en français dans les autres langues.
* **Muxage FFmpeg : réplique en cours gardée sur un sous-titre texte avancé.** Avec un décalage négatif, la réplique à cheval sur le début pouvait disparaître selon le découpage de la source ; elle commence désormais à zéro, raccourcie, comme avec le muxage natif.
* **Synchronisation physique : silence ajouté identique d'une version de FFmpeg à l'autre.** Sa longueur est calculée en échantillons par Muxiveo (l'arrondi de FFmpeg variait d'un échantillon).
* **Accélération TensorRT utilisée partout.** L'extension installée ne servait que dans le panneau Encodage : la ligne de commande, l'API et le Hybrid Studio restaient en Vulkan.
* **Débruitage MVO-R2 avec TensorRT aussi précis qu'en Vulkan.** Le recalage des images voisines était approché sur les images larges.
* **MaxCLL / MaxFALL mesurés sur l'image traitée**, aussi pour une source Dolby Vision profil 5 ou après l'abandon d'une intégration FEL.
* **HDR10+ de la source étendu à la cadence de sortie** quand l'intégration FEL et l'interpolation sont actives ensemble.
* **Réglages du moteur vidéo gardés** pendant un passage par le codec Copy.
* **HDR propre à chaque piste vidéo.** Dans un fichier à plusieurs vidéos, le type HDR, le profil Dolby Vision et les valeurs HDR10 d'une piste ne sont plus empruntés à une autre.
* **HDR10 statique lu avec le MediaInfo d'Ubuntu 24.04.** L'écran de mastering y était ignoré, et les MaxCLL / MaxFALL suivis de leur unité pouvaient être mal lus.
* **HEVC brut et TS Dolby Vision reconnus.** Le Dolby Vision est lu dans les images quand le conteneur ne l'annonce pas, et la copie vers MKV est toujours signalée Dolby Vision. Un HEVC brut s'encode avec sa cadence exacte.
* **MP4 Dolby Vision étiqueté `dvh1` plus refusé** en copie, en copie normalisée P8.1 ni dans la fusion Dolby Vision / HDR10+, qui accepte aussi les films TS.
* **Cadence jugée sur les vrais horodatages.** Un fichier coupé n'est plus pris à tort pour une cadence variable, et une cadence variable non annoncée est vue avant l'interpolation.
* **MEL plus annoncé FEL**, et couche d'amélioration d'un HEVC brut analysable.
* **Un traitement refusé en ligne de commande le reste.** `--sharpness off` et `--denoise off` ne sont plus réactivés par les réglages d'une piste du document.
* **Muxage natif d'un TS : pistes placées comme par FFmpeg**, y compris quand une seule est décalée.

---
---

<a name="english-version"></a>
# English Version

*Changes since v5.2.1.*

---

## New Features

### Cue-by-cue subtitle synchronization

* **Cue matching everywhere.** Two text subtitles (SRT, ASS, WebVTT) are no longer aligned by a plain correlation of time slots: Muxiveo compares cues one by one (normalized text, layout, duration), even across languages. Cadence differences (PAL 25 fps ↔ cinema 23.976 fps) are found without video metadata, cuts and local offsets are located, and a cut that no free interval can place without dropping a cue is flagged "to review". The same measurement is used in Sync Studio, from the Container track context menu, in Hybrid Studio and on the command line (`sync-scan`, `--auto-sync-all`, job source sync). The former correlation remains the fallback when too few cues match.
* **Native cue reading.** Text subtitles in an MKV are read directly (Cues index, otherwise a block scan), SRT / ASS / VTT files through their parser, without starting FFmpeg, compressed tracks (zlib, header stripping) included; the FFmpeg fallback is kept for other containers and other compressions.
* **A subtitle measurement only moves subtitles.** In jobs and Hybrid Studio, a donor measured through its subtitles gets its own sync for its text subtitles, whatever the audio-follow setting; its image subtitles (PGS, VobSub) are retimed with them (see below); only other image subtitles (DVB…) get a plain offset when the measurement is constant, otherwise keep their place with a warning. A sync set by hand on a track is overwritten neither by an automatic measurement nor by the measurement of a neighbouring track (only a measurement run on that track in the studio replaces it); it is kept when an exact job is exported and imported again (`sync_own` marker).
* **Sync Studio subtitle mode.** When the target and the reference are text subtitles, the studio shows the cues on a timeline (reference above, target below, links colored by gap), a matches table (start and end gaps, score, "Gaps > 1 frame" and "Unmatched" filters, "Next gap") and a side-by-side comparison of the selected pair's texts (differences highlighted between cues in the same language). Opening the studio or "Match again" never changes the sync; "Subtitle sync" measures and applies. Double-clicking a pair aligns its segment on the cue (the following segments move by the same amount), and the context menu also offers "Ignore this pair" (excluded from the session's next measurements) and "Restore ignored pairs". The summary counts the cues that the output will place differently from the view (reference cuts, source sync).
* **Listening to the planned output.** The studio's "Listen" button renders the chosen audio track in stereo (any loaded track, the last one chosen remembered per target) at the place it will have in the output file: offset, cuts, silences, cadence, mux route (native or FFmpeg, physical or container mode, packet-level copy trim of DTS / TrueHD tracks). Excerpts of 15, 30 or 60 s are rendered without decoding the movie from the start, with the reference and target cues shown during playback and a playhead on the timeline. The excerpt is only an indicative preview, and says so, when the launch would refuse the sync (for example cuts in container mode with rewriting disabled), when the track is not kept in the output or when the cadence conversion method is still undecided (played with `atempo`). Without Qt Multimedia, playback goes through ffplay and the displayed position is approximate.
* **Command line and API.** New `subtitle-cues` (cues of a track, `subtitle.cues` operation) and `sync-subtitle-compare` (pairs under a given calibration or a free measurement, `sync.subtitle_compare` operation) commands. `sync-scan --type subtitle` picks the target (first eligible subtitle, text first) and the reference by itself: an eligible subtitle in the target's language, otherwise the first eligible one (cross-language matching), of the target's kind first (text, PGS / VobSub), otherwise the first audio track (acoustic measurement). The calibration is still written alone (standard output, `--output-json`); for a subtitle ↔ subtitle measurement, the result of the `sync.scan` operation (API, `--log-format events`) adds a `subtitle_match` summary (method, pairs, median gap, junctions to review, measured confidence, origin of the cadence ratio), absent for an acoustic measurement.

### Image subtitles (PGS, VobSub) and OCR

* **Image subtitle reading.** PGS (MKV, `.sup`, M2TS, MP4) and VobSub (MKV, `.idx` / `.sub`, MP4) are read as exact screen states (FFmpeg decoder rules, colors and contrast changes included), compressed tracks included, under a shared memory cap (512 MiB).
* **Native image retiming.** Cuts, silences and cadence apply to PGS and VobSub as to text subtitles, on every route (container or physical remux, FFmpeg or native, encoding): display sets copied as-is when possible, otherwise regenerated; `shift-subs` also retimes a `.sup` or an image track.
* **Image matching.** Image ↔ image by fingerprint, image ↔ text by layout or recognized text; Sync Studio shows thumbnails, the image at its scale and, while listening, a video excerpt with the image overlaid (tone mapping of an HDR source).
* **MVO-OCR extension.** Text recognition in images (PP-OCR models on ncnn and Tesseract, per-language routing, license summary and a link to the notices before installing), Extensions page and `plugins install mvo-ocr`.
* **Conversion to SRT by OCR.** Right-click a PGS / VobSub track: "Extract as SRT (OCR)…" or "Convert to SRT through OCR in the output" (remux and encode; one cue per screen state, top position as `{\an8}`, retimed like the image). CLI / API: `extract --subtitle-convert srt`, `tracks[].subtitle_convert`.
* **Conversion review.** Doubtful cues (uncertain character) are listed in the log and images without text reported; all of them are fixed in Subtitle Studio, below their image, a repeated image in a single step. Corrections are kept in the session and the exact job (`tracks[].subtitle_corrections`, `extract --ocr-corrections`).

### Subtitles edited by hand

* **Cues moved on the timeline.** In Sync Studio, a cue is dragged with everything that follows it on the track, or on its own between its neighbours; its edges can be grabbed to lengthen or shorten it. Shift + drag draws a cut, Ctrl + Shift + drag a blank, and their edges can then be adjusted. Magnets snap to the reference cue (Alt suspends them), the timeline says what the gesture moves, sound included, and Ctrl+Z undoes it.
* **Subtitle Studio.** A dedicated page, "Edit the cues…" in the context menu of a Container track and a Sync Studio button open the same editor: the list of cues as the output will contain them, text, times, position at the top of the picture, split at the cursor, merge, delete, find and replace, filters (to review, changed, deleted), undo. Any text track (SRT, ASS, WebVTT) can be edited, style and settings preserved; a PGS / VobSub track kept as images accepts new times and deletions.
* **Preview on the video.** The editor shows the cue on the movie picture at the instant planned in the output, then plays a short excerpt with its sound. Font and position remain indicative: they depend on the player.
* **Nothing is lost.** The original file is never modified; edits follow the track through remux and encoding, are kept in the session and the exact job, and can be exported as a subtitle file. CLI / API: `tracks[].subtitle_edits`, `extract --subtitle-edits`.

### Sharper picture: Sharpness and finer interpolation

* **"MVO-Film enhancements" window.** One checkbox in the Filters card of the Encoding panel and its "Settings…" window bring together picture processing ("Enhance picture", manual denoising and sharpness settings, or no change) and smoothness (interpolation).
* **Sharpness.** New setting in this window: Auto by default with interpolation (can be unticked), off otherwise; Light, Medium and Strong strengths on request. It sharpens edges and textures in every frame, original and interpolated, as the last processing step; isolated grain and flat areas are left alone, with no halos and no highlight overshoot. CLI: `--sharpness off|auto|light|medium|strong`. Requires MVO video engine 1.16.0.
* **"Enhance picture" option.** A single choice for a sharp, contrasty, grain-free picture: all grain is removed, fabric weave and fine lines are kept, then edges and texture depth are brought out in every frame, with no halos. It replaces denoising and Sharpness, whose settings come back when you leave it. CLI: `--enhance`. Requires MVO video engine 1.16.0.
* **"Enhance faces".** An addition to "Enhance picture", off by default: blurry or damaged faces are rebuilt discreetly and stay stable from one frame to the next. No effect on animated films; best avoided on very old or badly damaged films. CLI: `--enhance-faces`. Requires MVO video engine 1.17.0.
* **Graphics card short on memory.** When the settings need more memory than the card has for TensorRT acceleration, Muxiveo goes back to normal processing by itself, with the same picture quality, and says so with a warning in the Encoding panel, in the log and on the command line.
* **Finer Quality and Ultra interpolation.** New `rife-v4.15-mvo2` model: grain and fine detail of the source are better kept in the created frames, fast mode included. With an older engine, the previous model is used and the log says so.
* **Faster Ultra and fast mode.** Ultra and the fast mode of Quality run markedly faster than with engine 1.15, except on extreme motion, which is still computed on full pictures so that no object is lost.
* **Better scene change detection.** Two dark shots, or shots of similar brightness, are no longer blended by interpolation: the engine also compares picture structure.

### Color depth preserved from end to end

* **A single rounding.** When denoising, interpolation or Sharpness follow one another, the engine chains them in 16 bits and only rounds on output.
* **No 8-bit step inside a 10-bit chain.** Tone mapping is written in 10 bits whenever the output or the video engine allows it. CPU NLMeans, limited to 8 bits, is never picked automatically for a source above 8 bits: without a usable Vulkan GPU, it must be requested ("CPU NLMeans (8-bit)", CLI `nlmeans-cpu`).
* **Warnings on advanced inputs.** An 8-bit reduction, or a range, matrix or transfer that contradicts the picture, is reported, never refused.

### Fewer copies, less disk space

* **Metadata inserted during final assembly.** Dolby Vision, HDR10+ and static HDR10 no longer make every tool rewrite the whole video: they are prepared on a reduced copy of a few MB, then inserted while the output file is written, with every frame checked. This applies to encoding, to the Dolby Vision / HDR10+ merge and to files corrected in HDR Studio.
* **Direct reading of the source.** Metadata from an MP4, a TS or a secondary track is read without copying the video to disk; Dolby Vision P7 is re-encoded, or copied as P8.1, without an intermediate file of the source.
* **Disk space announced before encoding.** The space needed is computed for each disk: a write that cannot fit is stopped before it starts, a mere estimate gives a warning, and a full disk is clearly reported.
* **Target size on hardware encoders in a single pass.** The video used to be encoded twice.
* **Less memory used with the video engine**, about 0.4 GB less in 4K.

### Dutch interface

* The interface, the messages and the command-line help are translated into Dutch. The language is chosen in Settings › Interface.

### HDR10+ Advanced identified

* **Flagged per track.** Files carrying HDR10+ Advanced next to HDR10+ are recognized and shown as "HDR10+ Adv" in the panels, the profiles and the output names. It is left untouched when copying; only HDR10+ is carried over when re-encoding.

## Fixes

* **FFmpeg muxing: a copied audio track moved earlier now starts at the requested instant.** Packets before the cut were piled up at the start of the track instead of being dropped.
* **Hybrid Studio in container mode: sync rewrite settings applied to episodes.** Episodes were prepared with the default settings (rewriting, advanced audio rewriting, bitrates) instead of those of the configuration.
* **Sync Studio: translated header.** The confidence and track labels of the header stayed in French in other languages.
* **FFmpeg muxing: the current cue kept on a text subtitle moved earlier.** With a negative offset, the cue straddling the start could disappear depending on how the source was split; it now starts at zero, shortened, as with native muxing.
* **Physical synchronization: the added silence is the same whatever the FFmpeg version.** Its length is computed in samples by Muxiveo (FFmpeg's rounding varied by one sample).
* **TensorRT acceleration used everywhere.** The installed extension was only used by the Encoding panel: the command line, the API and Hybrid Studio stayed on Vulkan.
* **MVO-R2 denoising with TensorRT as accurate as with Vulkan.** Alignment of neighbouring frames was approximate on wide pictures.
* **MaxCLL / MaxFALL measured on the processed picture**, also for a Dolby Vision profile 5 source or after a FEL integration is abandoned.
* **Source HDR10+ extended to the output frame rate** when FEL integration and interpolation are both enabled.
* **Video engine settings kept** while switching through the Copy codec.
* **HDR specific to each video track.** In a file with several videos, the HDR type, Dolby Vision profile and HDR10 values of a track are no longer borrowed from another one.
* **Static HDR10 read with the MediaInfo of Ubuntu 24.04.** The mastering display was ignored, and MaxCLL / MaxFALL values followed by their unit could be misread.
* **Raw HEVC and TS Dolby Vision recognized.** Dolby Vision is read from the frames when the container does not announce it, and a copy to MKV is always flagged as Dolby Vision. A raw HEVC file is encoded at its exact frame rate.
* **Dolby Vision MP4 tagged `dvh1` no longer refused** when copied, when copied as normalized P8.1, nor in the Dolby Vision / HDR10+ merge, which also accepts TS movies.
* **Frame rate judged on the real timestamps.** A trimmed file is no longer mistaken for variable frame rate, and an unannounced variable frame rate is detected before interpolation.
* **MEL no longer reported as FEL**, and the enhancement layer of a raw HEVC file can be analysed.
* **A processing step turned off on the command line stays off.** `--sharpness off` and `--denoise off` are no longer re-enabled by the settings of a track in the document.
* **Native muxing of a TS: tracks placed as FFmpeg does**, including when only one of them is offset.
