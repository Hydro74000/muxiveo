# 🎬 Muxiveo

Suite logicielle complète de préparation, remuxage sans perte et encodage vidéo/audio pour conteneurs MKV et MP4, intégrant la synchronisation acoustique multi-sources et un studio d'inspection et d'injection HDR / Dolby Vision.

> **La force de Muxiveo : le pipeline unifié en un seul clic.**  
> Là où le traitement vidéo impose d'ordinaire d'enchaîner 4 ou 5 logiciels différents (un outil de remuxage, un éditeur audio pour calculer les décalages, un encodeur vidéo, un injecteur Dolby Vision, un script d'interpolation), Muxiveo centralise l'ensemble du flux de production : **vous pouvez remuxer, réordonner vos pistes, éditer les métadonnées, synchroniser acoustiquement vos flux audio, injecter ou reconstruire le Dolby Vision / HDR10+, réencoder (GPU / CPU) et interpoler par IA en une seule et même exécution** — tout comme utiliser chacun de ces modules séparément selon votre besoin immédiat.

<div align="center">

**Français** | [English](README_EN.md)

[![Site officiel](https://img.shields.io/badge/Site%20Web-muxiveo.fr-2ea44f?style=flat-square&logo=googlechrome&logoColor=white)](https://muxiveo.fr/)
[![Version](https://img.shields.io/badge/version-v5.2.1-blue.svg?style=flat-square)](https://github.com/Hydro74000/Muxiveo/releases)
[![Plateformes](https://img.shields.io/badge/plateformes-Linux%20%7C%20Windows%20%7C%20macOS-informational.svg?style=flat-square)](#-téléchargement--installation-rapide)
[![Licence](https://img.shields.io/badge/licence-GPL--3.0-green.svg?style=flat-square)](LICENSE)
[![Documentation Wiki](https://img.shields.io/badge/Documentation-Wiki-orange?style=flat-square&logo=gitbook&logoColor=white)](https://github.com/Hydro74000/Muxiveo/wiki)

<br/>

💬 **Communauté Discord : [https://discord.gg/YGAjNjZHQC](https://discord.gg/YGAjNjZHQC)**  
🌐 **Site officiel : [https://muxiveo.fr/](https://muxiveo.fr/)**

<br/>

[![Soutenir via PayPal](https://img.shields.io/badge/Soutenir%20le%20projet-PayPal-00457C?style=for-the-badge&logo=paypal&logoColor=white)](https://paypal.me/muxiveo)  
*Muxiveo est 100 % gratuit, open source et sans publicité. Vos dons soutiennent son développement indépendant.*

</div>

---

## 🧭 Guide d'orientation rapide

| Votre objectif | Module Muxiveo | Traitement | Guide dédié |
|---|---|---|---|
| **Agencer un fichier MKV** (pistes, langues, titres, chapitres, sous-titres) | **Conteneur** | Copie sans perte (*Copy*) | [Guide Conteneur & Remux](https://github.com/Hydro74000/Muxiveo/wiki/Interface-et-usage#conteneur--encodage) |
| **Corriger le texte ou les horaires de sous-titres** | **Sous-titres Studio** | Édition réplique par réplique, aperçu sur la vidéo | [Guide Conteneur & Remux](https://github.com/Hydro74000/Muxiveo/wiki/Interface-et-usage#conteneur--encodage) |
| **Compresser, changer de codec ou convertir le son** | **Encodage** | Encodage GPU / CPU | [Guide Encodage vidéo et HDR](https://github.com/Hydro74000/Muxiveo/wiki/Encodage-video-et-HDR) |
| **Marier une vidéo 4K et l'audio/subs d'une autre édition** | **Studio d'Hybridation** | Calage acoustique FFT (*Zero Delay*) | [Guide Hybridation & Synchro](https://github.com/Hydro74000/Muxiveo/wiki/Hybridation) |
| **Inspecter, mesurer ou corriger le HDR (MaxCLL, DoVi)** | **HDR Studio** | Analyse et édition sans réencodage | [Guide HDR Studio](https://github.com/Hydro74000/Muxiveo/wiki/HDR-Studio) |
| **Transférer Dolby Vision / HDR10+ entre deux fichiers** | **Fusion DoVi / HDR10+** | Injection de métadonnées sans perte | [Guide Fusion DoVi](https://github.com/Hydro74000/Muxiveo/wiki/Interface-et-usage#fusion-dovi--hdr10) |
| **Retirer le grain et le bruit en gardant le détail** | **MVO-R2** (Moteur vidéo MVO, extension) | Débruitage neuronal GPU | [Guide Débruitage MVO-R2](https://github.com/Hydro74000/Muxiveo/wiki/Debruitage-MVO-R2) |
| **Fluidifier les mouvements (24 → 60 i/s)** | **MVO-RIFE** (Extension) | Interpolation neuronale GPU | [Guide MVO-RIFE](https://github.com/Hydro74000/Muxiveo/wiki/Plugin-MVO-RIFE) |
| **Automatiser les choix sur une série ou un lot** | **Profils** / **CLI** | Profils décisionnels & scripts | [Guide Profils](https://github.com/Hydro74000/Muxiveo/wiki/Profils) & [Guide CLI](https://github.com/Hydro74000/Muxiveo/wiki/CLI-headless) |

---

## 📦 Téléchargement & Installation rapide

Des paquets autonomes intégrant l'ensemble des dépendances et outils nécessaires (`ffmpeg`, `mediainfo`, `dovi_tool`, `hdr10plus_tool`) sont hébergés et téléchargeables exclusivement sur GitHub depuis la page des [Releases](https://github.com/Hydro74000/Muxiveo/releases) :

| Système | Format recommandé | Instructions de démarrage |
|---|---|---|
| **Linux** | **`Muxiveo-x86_64_allinc-*.AppImage`** | Rendre exécutable (`chmod +x`) et lancer. Tous les outils sont intégrés. Compatible avec *Gear Lever*. |
| **Linux / Windows sans NVEncC** | **`Muxiveo-x86_64_allinc_novidia-*.AppImage`**, **`Muxiveo-Setup-AllInc_NoVidia-*.exe`** | Variante AllInc plus légère, sans NVEncC : installé au premier lancement si un GPU NVIDIA est détecté (apt/dnf, sinon dossier utilisateur), ou plus tard depuis la page **Extensions**. |
| **Windows** | **`Muxiveo-Setup-*.exe`** | Installateur complet. Détecte et configure automatiquement l'environnement et les outils. |
| **macOS** | **`Muxiveo-*.dmg`** | Paquet pour macOS (Intel et Apple Silicon). Outils système installés automatiquement via Homebrew si absents. |
| **Homebrew** | Formule Linux / macOS | `brew tap Hydro74000/muxiveo && brew install muxiveo` |

* **Mises à jour intégrées** : Une notification s'affiche au démarrage lorsqu'une nouvelle version est disponible (avec notes de version détaillées). La mise à jour s'installe directement en un clic depuis l'application sous Windows (installeur), Linux (AppImage), macOS (.app dans Applications) et depuis les archives sources, avec sauvegarde automatique de la configuration et retour arrière sécurisé en cas d'échec. Les installations via Homebrew, Flatpak ou git se mettent à jour via leur gestionnaire habituel.

> [!TIP]
> **Intégration système** : Sur Linux, Windows et macOS, Muxiveo s'intègre automatiquement au menu contextuel *"Ouvrir avec..."* de votre explorateur de fichiers.
>
> 📖 Pour le détail des prérequis ou la résolution des accès dossiers Windows, consultez le [Guide d'installation complet](https://github.com/Hydro74000/Muxiveo/wiki/Installation) et le [Dépannage Windows](https://github.com/Hydro74000/Muxiveo/wiki/Troubleshooting-windows).

### 🖥️ Configuration requise

| Usage | Minimum | Recommandé |
|---|---|---|
| Assembler ou trier des pistes sans réencoder, synchroniser, sous-titres | 8 Go de RAM, aucune carte graphique nécessaire | 16 Go de RAM |
| Réencoder un film en 1080p | 8 Go de RAM | 16 Go de RAM, carte graphique récente |
| Réencoder un film en 4K, HDR ou Dolby Vision | 16 Go de RAM | 32 Go de RAM, carte graphique récente |
| Améliorations MVO-Film, film en 1080p | Carte graphique de 6 Go, 16 Go de RAM | Carte graphique de 8 Go |
| Améliorations MVO-Film, film en 4K, un seul traitement (débruitage ou fluidité) | Carte graphique de 8 Go, 16 Go de RAM | Carte graphique de 12 Go, 32 Go de RAM |
| Améliorations MVO-Film, film en 4K, tout activé (image, visages et fluidité) | Carte graphique de 8 Go, 32 Go de RAM | Carte graphique de 16 Go, 32 Go de RAM |
| Reconstruction Dolby Vision FEL (Merge FEL) | 16 Go de RAM, sans carte graphique (lent) | Carte graphique de 6 Go |

Les tailles indiquées pour la carte graphique sont celles de sa propre mémoire, encodage sur la même carte compris.

* **Quelles cartes ?** NVIDIA GeForce, AMD Radeon ou Intel Arc des dix dernières années environ, avec un pilote à jour. Par exemple : GeForce GTX 1660 ou RTX 2060 (6 Go), GeForce RTX 3070 ou RTX 4060, Radeon RX 7600 (8 Go), GeForce RTX 4070 (12 Go), GeForce RTX 4070 Ti SUPER, Radeon RX 7800 XT (16 Go).
* **Connaître la mémoire de sa carte** : sous Windows, Gestionnaire des tâches → Performance → GPU, ligne « Mémoire GPU dédiée ».
* **Film en 4K, tout activé, avec 8 Go** : fermez les jeux, le navigateur et les autres logiciels qui utilisent la carte, et gardez les réglages d'encodage courants. Avec les réglages NVEncC les plus poussés, la mémoire ne suffit pas.
* **Accélération NVIDIA (TensorRT, facultative)** : GeForce RTX, ou GTX 16, avec le pilote 575 ou plus récent. Mémoire de la carte : 6 Go en 1080p, 8 Go en 4K pour un seul traitement, 12 Go en 4K tout activé (16 Go recommandés). Si la carte est trop petite, Muxiveo revient de lui-même au calcul normal et vous prévient.
* **Sans carte graphique séparée** : la puce graphique intégrée au processeur convient aux améliorations MVO-Film, en beaucoup plus lent.
* **Systèmes** : Linux et Windows 10 ou 11 en 64 bits, macOS. Sur Mac, les extensions demandent une puce Apple (M1 ou plus récente) et macOS 12 (macOS 14 pour Merge FEL).
* **Espace disque** : prévoyez la taille du fichier de sortie, plus celle de la vidéo encodée pendant le traitement ; Muxiveo vérifie la place avant de commencer.

---

## 🎛️ Usage principal : Un pipeline unifié ou des outils à la carte

Muxiveo vous laisse une liberté totale d'exécution selon vos projets :
* **En une seule opération complète** : Préparez l'agencement des pistes dans **Conteneur**, définissez les traitements dans **Encodage**, ajustez le calage d'une piste audio par FFT ou appliquez une injection Dolby Vision, et lancez la totalité du flux en **un seul clic** via le bouton d'action unifié.
* **Ou séparément selon vos besoins** : Réalisez un simple remux sans perte en quelques secondes sans toucher à l'image, extrayez une piste de sous-titre, convertissez une piste audio de compatibilité, ou inspectez le HDR d'une vidéo de manière totalement autonome.

![Tableau des pistes et Remuxage dans Muxiveo](docs/assets/img/Muxiveo-fr-03.png)

### 1. Remuxage sans perte (*Zero-Loss*)
Le remuxage prépare un fichier MKV propre en quelques secondes, sans aucune recompression :

* **Glisser-déposer universel** : Déposez un ou plusieurs fichiers (MKV, MP4, MOV, TS, sous-titres `.srt` / `.ass`, pistes audio séparées) directement dans la fenêtre.
* **Sélection et réordonnancement** : Activez ou désactivez les pistes en un clic, et déplacez-les pour définir l'ordre exact du conteneur final.
* **Normalisation des métadonnées de pistes** : Édition des langues avec sélection normalisée BCP47 (ex: `fr-FR`, `en-US`), renommage des titres de pistes et attribution des drapeaux Matroska (*Par défaut*, *Forcé*, *Malentendant*, *Commentaire*, *Original*).
* **Moteur Matroska natif** : Muxiveo embarque son propre multiplexeur EBML natif pour assembler les flux sans intermédiaire, préserver les structures de tags complexes et maximiser la rapidité, avec repli transparent sur FFmpeg si le traitement l'exige.
* **Nettoyage des sous-titres EIA-608/708** : Détection et élimination des sous-titres incrustés obsolètes (*Closed Captions*) sans décompresser la vidéo ni toucher aux métadonnées HDR.
* **Extraction en un clic droit** : Enregistrez séparément une piste audio, de sous-titres ou vidéo, une pièce jointe (police, jaquette), le RPU Dolby Vision, les métadonnées HDR10+ ou les couches d'un Dolby Vision profil 7, sans réencodage.

### 2. Encodage sur-mesure & Accélération matérielle
Dès qu'une recompression ou une réduction de taille est requise, le panneau Encodage applique les réglages par piste :

![Panneau Encodage - Traitements vidéo et audio](docs/assets/img/Muxiveo-fr-08.png)

* **Pipeline matériel GPU complet** :
  * Décodage et encodage matériel sans solliciter le processeur principal : `cuda` pour NVENC, `qsv` pour Intel QuickSync, `vaapi` pour Linux VAAPI, `d3d11va` pour AMD AMF.
  * Prise en charge des architectures **NVIDIA NVENC / NVEncC** (préréglages P1 à P7, modes CQP/VBR), **Intel QSV**, **AMD AMF** et **VAAPI** sous Linux (avec gestion fine des modes CQP et du niveau de compression).
* **Encodeurs logiciels de référence** : Intégration de `libx265`, `libx264` et `libsvtav1` (AV1) pour une efficacité d'encodage maximale.
* **Gestion du débit et de la taille finale** :
  * **Qualité constante** : Facteur de compression constant (CRF pour x264/x265/SVT-AV1, CQP pour NVENC/VAAPI).
  * **Taille cible (Mio)** : Définissez la taille exacte désirée pour le fichier complet. La calculatrice intégrée répartit automatiquement le budget débit entre la vidéo et l'audio, en distinguant les postes mesurés et estimés.
  * **Double passe** : Automatiquement activée en ciblage de taille pour les encodeurs logiciels (`x264`, `x265`, `SVT-AV1`).
* **Flexibilité audio avancée** :
  * Recopie sans perte (*passthrough*) des formats haute fidélité : Dolby TrueHD avec métadonnées spatiales Dolby Atmos, DTS-HD MA, DTS:X, FLAC.
  * Transcodage multicanal de haute qualité en **E-AC-3**, **AAC** ou **FLAC**.
  * **Variantes audio indépendantes** : Générez par exemple une piste stéréo ou un flux de compatibilité AC-3 5.1 à partir d'un master TrueHD Atmos sans modifier la piste source d'origine.
* **Aperçu avant encodage** : Visualisez l'image encodée à l'instant de votre choix (ou tiré au hasard), avec tous les réglages de la piste, ou générez un court extrait vidéo pour juger le rendu avant de lancer le traitement complet.

> 📖 Pour approfondir les options d'encodage, les filtres et les profils de compression, consultez le [Guide de l'encodage vidéo et HDR sur le Wiki](https://github.com/Hydro74000/Muxiveo/wiki/Encodage-video-et-HDR).

---

## 🔬 Modules spécialisés

### 🎙️ Studio d'Hybridation & Synchronisation acoustique
*Associez la meilleure source vidéo (ex: master UHD 4K) avec les pistes audio et sous-titres d'une autre édition (ex: VF d'un Blu-ray ou d'une diffusion TV).*

![Synchro Studio - Visualiseur de formes d'ondes acoustiques](docs/assets/img/Muxiveo-fr-12.png)

* **Alignement acoustique par corrélation FFT** : Muxiveo analyse le signal audio réel des deux sources pour calculer le décalage temporel exact à la milliseconde près, sans se fier aux métadonnées des conteneurs. Une référence de n'importe quelle disposition (stéréo ↔ multicanal) est prise en charge en alignant automatiquement la piste de même langue.
* **Synchro à valider & paliers imperceptibles** : Si l'analyse continue rencontre des passages dissemblables (scènes doublées différemment, silences), une fenêtre interactive vous permet de relire les zones dans le Synchro Studio ou de valider le calage proposé sans blocage.
* **Références en chaîne & synchro par piste** : Synchronisez plusieurs sources en cascade (la modification d'une référence propage automatiquement son calage aux sources dépendantes, hauteur comprise). Un sous-titre peut également recevoir ses propres coupures ou sa propre cadence indépendamment de l'audio. Une piste peut aussi être recalée seule face à une autre piste du même fichier, même avec un seul fichier chargé.
* **Sous-titres recalés réplique par réplique** : Deux sous-titres texte (SRT, ASS, WebVTT) sont comparés réplique par réplique (texte, mise en page, durée), même d'une langue à l'autre. L'écart de cadence (PAL ↔ cinéma) est retrouvé sans métadonnées vidéo, les coupures et les décalages locaux sont localisés, et une coupure qu'aucun intervalle libre ne permet de placer est signalée à relire. La même mesure sert dans le Synchro Studio, au clic droit du Conteneur, dans le Hybrid Studio et en ligne de commande (`sync-scan`, `--auto-sync-all`) ; l'ancienne corrélation reste le repli. Une mesure faite sur un sous-titre ne déplace que les sous-titres du donneur. Les sous-titres image (PGS, VobSub) sont appariés eux aussi (empreinte d'image, mise en page, texte reconnu par l'extension MVO-OCR) et recalés nativement, coupures et cadence comprises, sans passer par du texte.
* **Synchro Studio en mode sous-titres** : Répliques de la référence et de la cible sur une frise reliées par leurs écarts, tableau des correspondances (écarts de début et de fin, score, filtres, « Écart suivant »), comparaison des deux textes (différences surlignées entre répliques de même langue). « Synchro sous-titres » mesure et applique, un double-clic aligne un segment sur une réplique, un couple douteux peut être ignoré. Pour les PGS / VobSub : vignettes sur la frise, image à son échelle dans la comparaison, aperçu vidéo avec l'image incrustée pendant l'écoute.
* **Sous-titres image convertis en SRT par OCR** : Clic droit d'une piste PGS / VobSub : « Extraire en SRT (OCR)… » ou « Convertir en SRT par OCR à la sortie » (remux et encodage ; la piste texte est recalée comme l'image). Reconnaissance par l'extension MVO-OCR (page Extensions : modèles PP-OCR et Tesseract, licences affichées). Les répliques douteuses sont listées au journal et se corrigent dans Sous-titres Studio, sous leur image (CLI : `extract --subtitle-convert srt`, `--ocr-corrections`).
* **Répliques déplacées à la souris** : Sur la frise du Synchro Studio, glissez une réplique avec toute la suite, ou elle seule ; saisissez ses bords pour l'allonger ou la raccourcir ; dessinez une coupe ou un blanc, puis ajustez-en les bords. Des aimants accrochent la réplique de référence, et tout s'annule (Ctrl+Z).
* **Sous-titres Studio** : Clic droit d'une piste > « Éditer les répliques… », bouton du Synchro Studio, ou page dédiée pour un fichier ouvert directement. La liste montre ce que contiendra la sortie : corrigez le texte et les horaires, scindez, fusionnez, supprimez, cherchez et remplacez dans toute la piste, passez d'une réplique douteuse à l'autre. L'aperçu montre la réplique sur l'image du film, puis lit l'extrait avec le son. Le fichier d'origine n'est jamais modifié ; les retouches sont gardées dans la session et s'exportent en fichier de sous-titres. Les pistes image (PGS, VobSub) gardées en image acceptent les nouveaux horaires et les suppressions.
* **Plusieurs donneurs & modèle d'assemblage** : Intégrez plusieurs fichiers donneurs par épisode (audio multilingue, sous-titres variés) et personnalisez langues et titres dans le modèle d'assemblage témoin appliqué à toute la saison.
* **Visualiseur de formes d'ondes superposées** : Forme d'onde bicolore zoomable (référence VO en vert, donneur VF en bleu), navigation temporelle sur les transitoires sonores.
* **Écoute de la sortie prévue** : La piste audio choisie est rendue (en stéréo) à la place qu'elle aura dans le fichier de sortie (décalage, coupures, cadence, mode de muxage), sur 15, 30 ou 60 s, avec les répliques de la référence et de la cible affichées pendant la lecture. L'écoute n'est qu'un aperçu indicatif, signalé, quand la synchro serait refusée au lancement, quand la piste n'est pas conservée dans la sortie ou quand la méthode de conversion de cadence reste à trancher (écoute en `atempo`).
* **Compensation de cadence** : Détection et conversion automatique des écarts de vitesse de défilement (ex: PAL 25 i/s ↔ cinéma 23.976 i/s). Le mode automatique choisit intelligemment entre `asetrate` et `atempo` selon l'analyse de hauteur tonale du son.
* **Détection des coupures & Calibration multi-segments** : Localisation des coupures publicitaires ou variantes de montage TV avec découpage de la timeline en segments indépendants recalés séparément.
* **Synchronisation physique (*Zero Delay*)** : Décalage physique réel du flux audio (insertion de silence ou découpe au paquet près) et réalignement des sous-titres texte (SRT, ASS, VTT) et image (PGS, VobSub). Cette méthode évite les désynchronisations constatées sur les téléviseurs et barres de son qui ignorent les tags de décalage virtuel de conteneur.
* **Hybridation par lots** : Appariement automatique des fichiers d'une saison entière par détection des motifs d'épisodes (`S01E01`), avec préparation parallèle optimisée, calibration et traitement groupé.
* **Recettes réutilisables** : Exportez la sélection des pistes et les réglages d'une saison, puis réimportez-les pour la saison suivante ou pour la ligne de commande.

![Synchro Studio : mode sous-titres, correspondances et comparaison des répliques](docs/assets/img/Muxiveo-fr-subtitle-sync.png)

> 📖 Consultez le [Guide d'hybridation et synchronisation](https://github.com/Hydro74000/Muxiveo/wiki/Hybridation) ainsi que la page [Qualité et dépannage audio](https://github.com/Hydro74000/Muxiveo/wiki/Synchronisation-qualite).

---

### 🌈 HDR Studio & Dolby Vision
*Inspection, audit, mesure réelle et manipulation des flux HDR statiques et dynamiques.*

![HDR Studio : Vue d'ensemble, Luminance et FEL Analyzer](docs/assets/img/Muxiveo-fr-hdr-montage.png)

* **Audit complet des métadonnées** : Visualisation instantanée des paramètres de mastering HDR10 (MDCV, MaxCLL/MaxFALL) et des métadonnées dynamiques Dolby Vision (RPU) et HDR10+. Détection des anomalies (comptages de trames incohérents, métadonnées génériques).
* **Mesure réelle sur l'image** : Calcul du MaxCLL et MaxFALL réels du métrage par analyse des pixels (mode rapide sur images clés en ~20 s, ou analyse intégrale).
* **Luminance et simulation d'affichage TV** : Courbes de luminance zoomables et simulation du rendu sur un téléviseur au pic réglable (100 à 10 000 nits) pour visualiser l'écrêtage et l'assombrissement.
* **Édition sans réencodage** : Correction des balises statiques HDR10, réalignement des blocs Dolby Vision L6/L11 et conversion du Profil 7 vers le Profil 8.1 universel.
* **FEL Analyzer & Intégration FEL (Extension mvo-fel)** :
  * Analyse de l'apport réel de la couche d'extension Full Enhancement Layer (Profil 7 FEL) par catégorie (ton, hautes lumières, détail, grain).
  * Comparateur avant/après en pleine résolution avec loupe et carte des écarts.
  * Reconstruction complète de l'image (Base Layer + Enhancement Layer) lors d'un réencodage pour ne perdre aucun détail du master original.
* **Fusion DoVi / HDR10+** : Injection des métadonnées dynamiques d'une édition vers le flux HEVC d'une autre édition, alignées automatiquement sur l'image (images en plus ou en moins, cadrage IMAX ou format large, zone active recalculée) et vérifiées plan par plan. Si l'image de la source donneuse est illisible, l'alignement peut être forcé sur les seules coupes de ses métadonnées (non vérifié sur l'image, signalé).
* **HDR10+ généré depuis le Dolby Vision** : Pour les TV sans Dolby Vision, métadonnées HDR10+ calculées sur l'image mesurée, une scène par plan Dolby Vision, à l'encodage comme en copie (flux patché sans réencodage).

> 📖 Pour découvrir l'ensemble des contrôles et des outils de mesure, consultez le [Guide HDR Studio](https://github.com/Hydro74000/Muxiveo/wiki/HDR-Studio) et le [Guide de l'extension Merge FEL](https://github.com/Hydro74000/Muxiveo/wiki/Plugin-Merge-FEL).

---

### 🧽 Débruitage IA (MVO-R2)
*Débruiteur appris du moteur vidéo MVO. Débruitage, netteté, amélioration de l'image et interpolation se règlent dans une seule fenêtre : panneau Encodage, Filtres, « Améliorations MVO-Film ».*

* **Fenêtre temporelle** : chaque image est débruitée à partir de 5 images recalées par le flux optique du réseau ; le grain et le bruit partent, le détail confirmé par les images voisines reste.
* **Auto par plan** : le dosage suit le grain mesuré de chaque plan (une source propre est à peine touchée) ; force Légère, Moyenne ou Forte au choix, films d'animation reconnus à leur genre, vitesse Rapide automatique en UHD.
* **Compensation de netteté** : rend une partie du détail fin retiré, seulement là où il est stable d'une image à l'autre.
* **HDR, Dolby Vision, FEL** : traitement en 10 bits, MaxCLL / MaxFALL conservés ou mesurés sur l'image débruitée, métadonnées dynamiques copiées et contrôlées ; débruitage puis interpolation dans le même passage.
* **Netteté** (Auto d'office avec l'interpolation, à décocher au besoin ; Légère, Moyenne ou Forte au choix) : accentue les contours et les textures de toutes les images en dernier traitement, sans halo ni dépassement des hautes lumières ; en Auto, la force s'ajuste zone par zone sur les images interpolées pour retrouver le détail des images du film.
* **Améliorer l'image** (automatique, désactivée par défaut) : image nette, contrastée et sans grain ; retire tout le grain en gardant la trame des tissus et les traits fins, puis accentue contours et relief sur toutes les images, sans halo. Remplace débruitage et Netteté, dont les réglages sont gardés. Option « Améliorer les visages » (désactivée par défaut, moteur vidéo récent) : redonne leur détail aux visages flous.

> 📖 Consultez le [Guide du débruitage MVO-R2](https://github.com/Hydro74000/Muxiveo/wiki/Debruitage-MVO-R2).

### 🏎️ Fluidification d'image IA (MVO-RIFE)
*Multiplication de la cadence d'images par réseau de neurones avec accélération GPU.*

* **Cadences cibles** : Facteurs fixes (×2, ×3, ×4) ou normalisation cinéma vers haute cadence (23,976/24 → 59,94/60 i/s via facteur ×2.5).
* **Moteur hybride** : Associe le modèle d'interpolation RIFE v4, la compensation de mouvement par blocs et le flux optique matériel NVIDIA (NVOF). Un sélecteur entraîné choisit pour chaque zone de l'image le meilleur candidat afin d'éliminer les déformations sur les textures répétitives et les mouvements rapides.
* **Détail conservé** : le modèle affiné par Muxiveo garde le grain et le détail fin de la source sur les images créées ; les changements de plan, même entre scènes sombres, sont reconnus à la structure de l'image.
* **Accélération TensorRT** : Extension optionnelle exploitant les cœurs Tensor des cartes NVIDIA RTX pour accélérer l'inférence (interpolation et débruitage).

> 📖 Consultez le [Guide de l'interpolation MVO-RIFE](https://github.com/Hydro74000/Muxiveo/wiki/Plugin-MVO-RIFE) et l'[Accélération TensorRT](https://github.com/Hydro74000/Muxiveo/wiki/Plugin-TensorRT).

---

### 🧩 Écosystème d'extensions (muxiveo-plugins)
*Distribution et maintenance indépendante des modules spécialisés.*

Certaines fonctionnalités avancées (le **moteur vidéo MVO** pour le débruitage MVO-R2 et l'interpolation MVO-RIFE, l'accélération neuronale **TensorRT** et la reconstruction 12-bit **Merge FEL**) sont développées et distribuées sous forme d'extensions modulaires. L'encodeur NVIDIA **NVEncC** s'installe et se met à jour depuis la même page.

* **Dépôt officiel** : Toutes les extensions sont packagées, versionnées et publiées sur le dépôt GitHub dédié [Hydro74000/muxiveo-plugins](https://github.com/Hydro74000/muxiveo-plugins).
* **Gestion intégrée en un clic** : Depuis la page **Extensions** de la barre latérale, vous pouvez installer, mettre à jour ou supprimer ces modules directement dans l'interface, sans redémarrer Muxiveo. L'application vérifie la compatibilité de votre matériel et l'intégrité des fichiers par empreinte SHA-256.
* **Pilotage en ligne de commande** :
  ```bash
  muxiveo --cli plugins list
  muxiveo --cli plugins install mvo-rife
  muxiveo --cli plugins install mvo-rife-trt --accept-license
  muxiveo --cli plugins update
  ```

> 📖 Consultez le [Guide complet des extensions sur le Wiki](https://github.com/Hydro74000/Muxiveo/wiki/Plugins).

---

### 🏷️ Métadonnées TMDB & Fichiers NFO
* **Recherche intégrée TMDB** : Interrogation directe de la base The Movie Database pour films et séries avec détection automatique des saisons et épisodes.
* **Tags Matroska normalisés** : Renseignement automatique des champs officiels (`DATE_RELEASED`, `GENRE`, `DIRECTOR`, `CAST`, `SYNOPSIS`, `SEASON`, `EPISODE`).
* **Jaquettes haute résolution** : Téléchargement et intégration des affiches officielles sous forme de pièces jointes MKV.
* **Génération de fichiers `.nfo`** : Création automatique d'une fiche technique au format standard à côté du fichier exporté, compatible Plex, Jellyfin et Kodi.

---

### 🎯 Profils décisionnels & Automatisation
*Automatisez l'application de vos règles sur des dossiers complets.*

![Éditeur de profils décisionnels dans Muxiveo](docs/assets/img/Muxiveo-fr-14.png)

* **Règles conditionnelles réutilisables** : Définissez vos critères de sélection (ex: *"Sélectionner la meilleure VO Atmos et la meilleure VF EAC3/AC3, exclure les pistes de commentaires, activer le drapeau forcé sur les sous-titres appropriés"*).
* **Modèle de nom de sortie (`output_template`)** : Définissez un gabarit dynamique de nom de fichier (ex: `{title} ({year}) [{resolution} {hdr_format}]`) qui s'adapte automatiquement aux pistes sélectionnées et aux métadonnées TMDB, utilisable dans l'éditeur, Conteneur, Hybrid Studio et en CLI.
* **Renommage par gabarits** : Formatez automatiquement les titres de pistes selon vos motifs personnalisés (ex: `{lang_name} {codec} {channels}`).
* **Éditeur visuel low-code** : Créez et ajustez vos profils directement dans l'interface avec prévisualisation en direct piste par piste, ou appliquez-les par lot en ligne de commande.

> 📖 Consultez le [Guide complet des profils](https://github.com/Hydro74000/Muxiveo/wiki/Profils).

---

## 💻 Utilisation en ligne de commande (CLI Headless)

Muxiveo intègre une CLI complète sans interface graphique, adaptée aux serveurs NAS, aux conteneurs et aux scripts d'automatisation :

![Muxiveo CLI en terminal](docs/assets/img/Muxiveo-cli-terminal.png)

```bash
# Remuxage simple avec métadonnées TMDB et profil décisionnel
muxiveo --cli remux -i source.mkv -o sortie_propre.mkv --profile "Standard" --auto-tmdb

# Hybridation automatique de deux sources avec calage acoustique FFT
muxiveo --cli hybrid --ref video_4k.mkv --donor audio_vf.mkv -o sorties/ --auto-sync

# Traitement par lots sur un dossier complet de série
muxiveo --cli batch --profile "Series" --input-dir "Saison 01" --output-dir "Sorties" --recursive --auto-tmdb

# Inspection détaillée du HDR et analyse de la couche Dolby Vision FEL
muxiveo --cli inspect master.mkv --hdr measure --hdr-fel

# Encodage, extraction, correction HDR, synchro, administration
muxiveo --cli encode -i film.mkv -o film.x265.mkv --video-codec libx265 --crf 18
muxiveo --cli extract -i film.mkv --track v:0 --layer rpu -o film.rpu.bin
muxiveo --cli hdr-patch -i film.mkv -o film.hdrfix.mkv --light-levels suggested --mdcv suggested
muxiveo --cli sync-scan --ref uhd.mkv --target vf.mkv --type subtitle --detect-cuts
muxiveo --cli config set ui.theme light

# Aide complète (traduite) et API JSON
muxiveo --cli help encode
muxiveo --cli call media.inspect --request requete.json
muxiveo --cli serve        # worker JSON-RPC sur stdio pour un outil local
```

Toutes les fonctions de l'interface (sauf Fusion DoVi) existent en ligne de commande. Pour piloter Muxiveo
depuis un script ou un autre logiciel, chaque fonction s'appelle aussi en JSON (`call`) ou via un processus
de service (`serve`) qui suit plusieurs traitements à la fois.

> 📖 Référence complète : `muxiveo --cli help --all`, [docs/cli/reference.md](docs/cli/reference.md) ; guide par tâche : [docs/cli/README.md](docs/cli/README.md) ; API : [docs/cli/api.md](docs/cli/api.md) ; wiki : [CLI headless](https://github.com/Hydro74000/Muxiveo/wiki/CLI-headless).

---

## 🛠️ Exécution depuis les sources

Pour exécuter ou contribuer au projet directement depuis les sources Python :

```bash
# 1. Cloner le dépôt
git clone https://github.com/Hydro74000/Muxiveo.git
cd Muxiveo

# 2. Installer les dépendances Python et vérifier les outils système
python3 setup.py

# 3. Lancer l'application
python3 main.py
```

*Prérequis : Python 3.10+ et PySide6 6.6.0+.*

---

## 💬 Communauté & Soutien

Muxiveo est un projet indépendant, **100 % gratuit, open source et développé sans aucune publicité**.

<div align="center">

### Rejoindre la communauté Discord

Pour poser vos questions, échanger sur les méthodes de remuxage et d'encodage, ou partager vos profils décisionnels :

[![Rejoindre le Discord](https://img.shields.io/badge/Discord-Rejoindre%20la%20communaut%C3%A9-5865F2?style=for-the-badge&logo=discord&logoColor=white)](https://discord.gg/YGAjNjZHQC)

---

### Soutenir le projet

Si Muxiveo vous fait gagner du temps au quotidien et que vous souhaitez encourager son développement continu :

[![Faire un don via PayPal](https://img.shields.io/badge/Soutenir%20via-PayPal-00457C?style=for-the-badge&logo=paypal&logoColor=white)](https://paypal.me/muxiveo)

<a href="https://paypal.me/muxiveo">
  <img src="https://raw.githubusercontent.com/stefan-niedermann/paypal-donate-button/master/paypal-donate-button.png" alt="Soutenir avec PayPal" width="160" />
</a>

</div>

---

## 📄 Licence & Crédits

Projet distribué sous licence **GNU General Public License v3.0**. Consultez le fichier [LICENSE](LICENSE) pour plus de détails.  
Muxiveo s'appuie sur des composants libres essentiels : `FFmpeg`, `MediaInfo`, `dovi_tool`, `hdr10plus_tool`, `NVEncC` et `PySide6`. Voir `NOTICE` et `SOURCES.md`.  
Confidentialité (communications réseau : TMDB, mises à jour, extensions) : voir [PRIVACY](PRIVACY).
