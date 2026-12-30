# API de Muxiveo : couche de service, `call`, worker `serve`, événements

Chaque fonction du CLI est une **opération** de la couche de service (`core/service/`) : une
requête JSON typée, des événements pendant l'exécution, un résultat JSON. Les commandes du CLI
en sont des adaptateurs ; trois entrées donnent accès au contrat brut : `call` (un appel par
processus), le worker `serve` (JSON-RPC sur stdio, plusieurs jobs) et l'import Python.

## Catalogue

59 opérations, par famille :

| Famille | Opérations |
|---|---|
| Média | `media.inspect`, `media.validate`, `media.preview`, `media.run`, `media.batch`, `media.extract`, `media.bluray_titles` |
| Encodage | `encode.preview_capture`, `encode_preset.list/show/save/import/export/delete` |
| HDR | `hdr.inspect`, `hdr.patch` |
| Synchro | `sync.scan`, `sync.subtitle_compare`, `subtitle.cues`, `subtitle.export_images`, `sync.shift_subtitles`, `sync.waveform`, `calibration.show/edit/compose/invert` |
| Hybrid | `hybrid.plan`, `hybrid.run` |
| Profils, TMDB | `profile.validate/preview/apply/batch`, `profile.list/show/save/delete/capture`, `tmdb.search`, `tmdb.details` |
| Système | `system.version`, `system.tools`, `system.capabilities`, `schema.get`, `config.path/show/get/set/unset/reset`, `workdir.list/clean`, `plugins.list/install/update/remove`, `nvencc.status/install/remove`, `app.update_install` |

```bash
muxiveo --cli operations                          # liste
muxiveo --cli operations --describe media.extract # requête, résultat, erreurs, événements, nature
muxiveo --cli schema --version api                # catalogue complet en JSON (base OpenAPI / JSON-RPC)
```

Chaque description publie le schéma de la requête et du résultat, les codes d'erreur, les événements
possibles (`progress` pour les opérations qui en publient, `artifact` pour celles qui écrivent) et :

- `long_running`, `mutating` (écrit des fichiers ou la configuration), `uses_gpu` ;
- `privileged` : modifie la configuration, les extensions, NVEncC, l'installation ou nettoie le
  dossier de travail — refusée sans autorisation explicite (voir plus bas) ;
- `queue` : classe d'ordonnancement — `job` (produit ou transforme des médias), `analysis` (inspection,
  aperçus, analyses) ou `exclusive` (opérations privilégiées et lecture de la configuration : exécutées
  seules).

Les documents portés par les requêtes sont décrits une fois (`$defs` : `job`, `encode_block`,
`decision_profile`) et reliés par `$ref` ; `job` est fermé comme l'admission (clé inconnue refusée,
clés internes `_…` / `$…` ignorées — sauf dans les objets `sync`, `flags` et le bloc `encode`, qui les
refusent —, noms de `variables` et tables libres) et l'admission d'une requête vérifie le job contre ce
schéma : le client et le service rendent le même verdict (seuls l'ordre croissant des segments d'une
calibration et ses champs non publiés relèvent de son propre contrat). Les motifs publiés marquent la fin
du texte de façon portable (`(?![\s\S])`) : même lecture en ECMA-262 et en Python. Les résultats sont typés : fiche
d'inspection et pistes (`hdr_type` publié par son libellé, `hdr_label` : HDR affiché, HDR10+ Advanced compris ; `hdr10plus_advanced` par piste), sorties d'extraction, entrées de lots,
réglages, presets, profils, titres Blu-ray, capacités, extensions, verdicts FEL, TMDB. Restent des
objets décrits (contenu documenté ailleurs) : plans de `media.validate/preview`, rapports HDR, plans
Hybrid, calibrations. Chaque document publié (catalogue, `--describe`) est autonome : toute `$ref` s'y
résout.

## Appeler une opération (`call`)

```bash
muxiveo --cli call media.extract --request requete.json      # chemins relatifs au dossier du fichier
echo '{"inputs": ["/media/film.mkv"]}' | muxiveo --cli call media.inspect --request -
muxiveo --cli call config.set --allow-privileged --request reglage.json
```

**Requête** : objet JSON **strict**, documents `job` (contrat `schema --version 1` / exact-job) et
blocs `encode` compris ; un profil décisionnel porté par `profile.save` est vérifié contre
`$defs/decision_profile_input` (`version` et `kind` complétés) puis par les règles des profils (identifiants de
règles uniques, syntaxe des expressions), ses autres clés conservées ; un preset d'encodage
(`encode_preset.save`, `encode_preset.import`) contre le schéma publié du preset. Les profils sont rendus tels
qu'enregistrés (`$defs/profile_document`) ; un preset enregistré aux champs non conformes (fichier écrit à la
main) est signalé dans `load_errors` (`encode_preset.show` : `validation`), jamais publié. Refusés dès la lecture (`invalid_request`, avec le
chemin de chaque champ en cause, ex. `job.sources[0].sycn`, `job.encode.video.default.crf`) : clé
inconnue, type incorrect, valeur hors bornes ou hors énumération, format HDR10 statique invalide
(`static_hdr.master_display`, `static_hdr.max_cll` ; texte vide = valeurs de la source), champ requis
absent ou `null` non autorisé ; un entier peut s'écrire `1.0` (sémantique JSON) ; nombres limités à la
plage des flottants double précision (RFC 8259 § 6), imbrication à 64 niveaux, clés de 256 caractères au plus ;
au plus 100 écarts détaillés par requête refusée (un dernier écart donne le nombre des autres, ou une borne
inférieure) ; chemins relatifs résolus contre le dossier de référence limités à 16 Mio de caractères ; `~utilisateur` inconnu refusé ; expressions
de critères imbriquées sur 64 niveaux au plus. Ce qui dépend des sources et de la machine (pistes sélectionnées,
encodeurs et presets disponibles, géométrie Dolby Vision + NVENC) est refusé à la validation
(`validation`), comme au lancement. Les documents des commandes historiques (`--config`, `--template`,
`--batch`, exact-jobs) restent **tolérants** : clé inconnue signalée (`warning`, code `unknown_key`)
et ignorée — sauf dans les objets fermés du contrat (`sources[i].sync`, `tracks[i].sync`, `flags`), qui la
refusent (`invalid_request`, code retour 2). Un fichier désigné par une requête (`template`, `batch` de
`media.batch`) est un document : tolérant aussi, ses chemins contrôlés comme ceux de la requête.
Exemples : `docs/cli/examples/`.

**Réponse** (stdout, un objet JSON indenté) ; `status` = état terminal du job :

```json
{"api_version": 1, "operation": "media.extract", "job": "…", "status": "succeeded", "result": {"outputs": [ … ]}}
{"api_version": 1, "operation": "media.extract", "job": "…", "status": "failed",
 "error": {"code": "validation", "message": "…", "details": []}}
```

## Requêtes de l'API : chemins et redirections

Règles communes à `call`, `serve` et l'intégration Python (les commandes historiques gardent leur
comportement) :

- **Dossier de référence** : une valeur relative (sources, sorties, `work_dir`, calibrations, pièces
  jointes, chapitres importés, preset ou profil désigné par un fichier) est résolue depuis le dossier du
  fichier de requête (`call --request fichier.json` ; avec `--request -`, le dossier courant), le
  `base_dir` de la soumission (`serve`) ou celui du contexte (Python) ; sans dossier de référence, elle
  est **refusée** — jamais résolue depuis le dossier courant d'un worker. Un gabarit de sortie rendu
  relatif se place d'abord dans le dossier de sortie (`output` terminé par `/`, `output_dir` d'un lot),
  sinon dans le dossier de référence, sinon il est refusé. Chemins de documents et sorties utilisés tels
  qu'admis (blancs compris ; `~` = dossier personnel) ; une référence de profil (nom ou fichier) est
  lue sans ses blancs de début et de fin.
- **Chemins inutilisables** refusés : absolus pour un autre OS (`C:/film.mkv` sous Linux) ou ambigus
  sous Windows (`C:film.mkv`, `\film.mkv`).
- **Pas de redirection** : un document ne désigne jamais un exécutable (clés de job `ffprobe` /
  `mediainfo` hors contrat : refusées en requête, signalées et sans effet dans un document historique ;
  outils = configuration ou options de l'appel), `tmdb_cover` doit venir de `https://image.tmdb.org/`,
  les clés internes `_…` du premier niveau d'un document sont retirées (plus profondes : ignorées, sauf
  dans `sync`, `flags` et le bloc `encode`, qui les refusent).
- **Paramètres libres de l'encodeur** (`extra_params`, presets compris) : limités aux options de
  l'encodeur — options privées et options d'encodage vidéo pour FFmpeg (sans option de la ligne de
  commande homonyme : `-stats`…), options d'encodage de `--help` pour NVEncC (sans entrées, sorties,
  journaux, filtres `--vpp-*`, chargeurs `--option-file` / `--avsdll`) — contrôlés tels que la commande
  les transmettra ; une option réservée au workflow (codec, mapping, filtres déjà posés) est refusée.
  Chaînes `-x265-params` / `-svtav1-params` : syntaxe seule. Les options d'encodeur qui nomment un
  fichier (`-passlogfile`, `csv=`) restent permises.
- **Champs de filtres bornés** (pour tous les appelants, interface comprise) : YADIF, algorithme de
  tone mapping… limités à leurs valeurs ; une valeur libre ne peut plus ajouter un filtre.

## Opérations privilégiées et files

Les opérations `privileged` (`config.set/unset/reset`, `workdir.clean`, `nvencc.install/remove`,
`plugins.install/update/remove`, `app.update_install`) sont refusées (`forbidden`, code retour 3) sans
autorisation explicite : `call --allow-privileged`, `serve --allow-privileged`,
`ExecutionContext.create(allow_privileged=True)` ; les commandes historiques (`config set`,
`plugins install`…) restent autorisées. `app.update_install` renvoie `restart_required` (vrai si la
version est installée ou programmée : le processus doit se terminer).

Le gestionnaire de jobs (`serve`, Python) ordonnance par `queue`, en FIFO par classe : au plus
`max_jobs` jobs (défaut 1) et `max_analyses` analyses (défaut 2) en parallèle — un client reste réactif
pendant un long encodage ; une `exclusive` attend que tout soit terminé, s'exécute seule et fait
barrière (rien de soumis après elle ne démarre avant elle) ; la configuration est relue après elle.

## Événements

Une ligne JSON par événement (stderr avec `call`, notifications `job.event` avec `serve`) :

```json
{"v": 1, "job": "j1", "parent": null, "seq": 4, "ts": "2026-11-14T08:00:00.000Z", "type": "progress", "pct": 42.5, "stage": "…"}
```

| `type` | Contenu |
|---|---|
| `state` | état du job : `queued` (gestionnaire), `running`, puis `succeeded`, `partial`, `failed` ou `cancelled` |
| `log` | message (`level` : `debug`, `info`, `ok`, `error` ; `message`, `origin`) |
| `progress` | `pct`, `stage` (identifiant stable : `download`, `assembly`, `metadata`, couches d'extraction, étapes de `hdr.patch`…), `label` (texte), encodage : `fps`, `frame`, `eta_s`, `track` / `track_count`, `pass_index` / `pass_count` |
| `warning` | `message`, `code` toujours présent (`unknown_key`, `extract_skipped`, `cancel_too_late`, `sync_unverified`, `sync_uncertain`, `nvencc_install`, `hdr_patch_plan`, `dovi_rpu_completed` (`ranks`, `frames`), `tool_length_mismatch`, `sync_unavailable` (Hybrid : `episode`, `donors` ; récapitulatif de fin : `episodes`), `event_too_large`, `unspecified`) ; synchro : `kind`, `zones`, `windows`, `spread_ms`, `shift_ms` |
| `artifact` | fichier produit (`kind` : `output`, `exact-job`, `preview-image`, `calibration`…, `path`) |
| `result` / `error` | fin du job |

`seq` croît sans trou par job (depuis `queued` avec le gestionnaire) ; `parent` relie les jobs enfants
à leur lot. Le schéma (`event` du catalogue) décrit chaque variante.

## Lots, jobs enfants, résultats partiels

`media.batch`, `profile.batch`, `hybrid.run` : un job enfant par élément (événements `parent` = lot).
Le résultat du lot liste chaque élément (état, sortie, erreur, `job` = identifiant de son job enfant,
`null` quand l'élément n'en a pas, ex. épisode Hybrid seulement exporté : aucun événement enfant) avec
`status`, repris par l'état terminal du lot, l'enveloppe de `call` et le code retour ; `job` n'existe que
dans le résultat de service (résumé de lot et rapport Hybrid écrits sur disque inchangés) :

- `succeeded` : tous réussis (code retour 0) ;
- `partial` : au moins un réussi et au moins un en échec ou annulé ;
- `failed` / `cancelled` : aucun réussi.

Lot non entièrement réussi : code retour 7, comme la commande `batch`. Une sortie publiée reste
publiée quel que soit le sort des suivants. Toutes les sorties sont préparées puis toute collision est
refusée **avant** le premier job.

## Annulation

Ctrl+C (CLI), `job.cancel` (`serve`) ou jeton (`CancelToken`, Python) : processus arrêtés, fichier
`.partial` et dossier de travail supprimés, état terminal `cancelled` émis après le nettoyage complet.
Un job en file est retiré aussitôt (`error` puis `state: cancelled`). Remux et encodage : une annulation
arrivée après la publication de la sortie laisse l'opération réussie avec l'avertissement
`cancel_too_late`. Extraction de plusieurs éléments : les sorties déjà publiées restent (événements
`artifact`), l'opération se termine `cancelled`. Dans un lot : le job en cours est annulé puis le lot
s'arrête. `nvencc.install` : annulée avant la mise en place, l'installation précédente reste intacte ;
une annulation reçue après la mise en place laisse l'opération réussie (installation acquise).

## Erreurs et codes retour

| `error.code` | Sens | Code retour du CLI |
|---|---|---:|
| `invalid_request`, `unknown_operation` | requête mal formée, opération inconnue | 2 |
| `validation`, `forbidden` | requête refusée par les règles métier ; opération privilégiée non autorisée | 3 |
| `tool_missing` | outil absent (FFmpeg, dovi_tool, extension…) | 4 |
| `output_exists` | sortie existante sans `force` | 5 |
| `workflow_failed`, `busy`, `cancelled` | échec, ressource occupée (ou file pleine), annulation | 6 |
| `partial` (ou `status` d'un lot autre que `succeeded`) | lot partiel, en échec ou interrompu | 7 |

Avec `call`, une opération réussie renvoie 0 : son état métier (mise à jour disponible, synchro à
relire…) est dans `result`.

**Sorties et `force`.** Sans `force`, une destination n'est jamais remplacée, même par deux appels
simultanés (deux processus, ou plusieurs jobs d'un même worker) : la destination est réservée jusqu'à la
publication, le premier écrit et l'autre reçoit `output_exists` (ou `busy` s'il arrive pendant l'écriture).
Vaut pour les médias (remux, encodage, extraction, `hdr.patch`) et les documents (`calibration.*`,
`encode_preset.export`, `sync.shift_subtitles`). Les captures d'`encode.preview_capture` reçoivent toujours
un nom libre (`-1`, `-2`…). Remplacés sans condition, comme annoncé : `sync.scan` (`output_json`),
`hybrid.plan` (`save_recipe`), `hybrid.run` (`report_json`), rapports et moments FEL d'`hdr.inspect`.

**Hybrid : synchro impossible.** Synchro automatique (`sync: auto`) d'un donneur sans paire de référence (audio
du master pour un donneur audio ; sous-titre ou audio du master pour un donneur sous-titre) : l'épisode est en
**échec** (aucune sortie, jamais un décalage nul en silence), la saison **continue** quel que soit
`continue_on_error` ; un `warning` `sync_unavailable` par épisode, puis un récapitulatif en fin de saison ; liste
`sync_unavailable` (`episode`, `donor`, `reason`) dans le résultat de `hybrid.plan` et `hybrid.run`. Préparation
sans calibration (Hybrid Studio, synchro différée) : jamais signalée à ce stade.

**Comptes rendus de mise à jour.** `app.update_install` rend dans `previous` les comptes rendus non signalés des
mises à jour **de cette installation** (deux installations dans un même dossier ne se mêlent jamais). Ils ne sont
marqués signalés qu'une fois le résultat écrit et confirmé : réponse vidée sur stdout (`call`, `--log-format events`),
journal vidé sur stderr (`version --install` en `text` / `jsonl`), trame `job.event` du résultat vidée (`serve` ;
trame remplacée par `event_too_large`, client parti ou rupture : non marqués). Sinon ils sont rendus de nouveau au
prochain appel, même si le dossier de travail a été supprimé entre-temps (journal par installation).

**Nombre d'images d'une mesure.** Une mesure complète de l'image (`hdr.inspect` niveaux `dynamic` /
`measure`, `hdr.patch`) est comparée au compte de la piste : compte de l'inspection absent ou différent → compte
exact des paquets (une lecture de la piste, annulable) ; écart confirmé → mesure écartée du cache, ou refusée si
elle est neuve. `hdr.inspect` niveau `static` ne compte jamais. Le rapport porte
`measurement.frames_status` : `verified` (compte exact égal, mémorisé dans le cache), `quick_match` (compte de
l'inspection égal, non compté) ou `unverified` (aucun compte, compte illisible, mesure par images clés) ; les
valeurs mesurées d'une mesure `unverified` sont marquées « nombre d'images non vérifié ». HDR10+ recalculé
(`hdr10plus.recompute`, `realign` `hdr10plus`) : compte exact égal **exigé** à la préparation du plan (dry-run
compris), écart ou compte illisible → refus, rien n'est écrit ; à l'exécution, un JSON recalculé d'un autre nombre
d'images ou un `mismatched lengths` de `hdr10plus_tool inject` → `workflow_failed` (avertissement
`tool_length_mismatch` pour un HDR10+ extrait, inchangé).

**Garantie de décodage (extension mvo-fel).** `measurement.decode_level` et `fel.decode_level` (la plus faible des
instants, décompte dans `fel.decode_levels`) : `g0` (décodage processeur), `g1+` (décodage GPU, chaque image comparée
au décodage processeur ; captures du FEL Analyzer), `g1` (décodeur GPU vérifié au départ ; mesures et encodages) ou
`unknown` (extension antérieure à 0.7.0, ancien cache). Décodage GPU interrompu : reprise unique et complète en
décodage processeur, signalée au journal. Diagnostic : `MVO_FEL_DECODE=cpu` impose le décodage processeur.

**Sorties annexes.** Une annexe (rapport, calibration, template, résumé de lot, exact-job, recette, NFO, PNG des
moments FEL) n'est jamais écrite sur un fichier que la requête lit ou produit : source, B d'une comparaison,
document de la requête (`call --request`, `--config`, `--template`, `--batch`, recette, profil), sortie
planifiée ou autre annexe — liens symboliques et physiques compris. Le contrôle porte sur **toutes** les annexes
avant la première écriture et le premier job (lot, saison Hybrid : rapport, exact-jobs, NFO de chaque épisode ou
job qui en écrit un ; aucun NFO réservé en aperçu ni en export) : collision → `invalid_request`, rien n'est
écrit ni exécuté. Une annexe existante sans lien avec la requête est remplacée. Moments FEL : PNG écrits dans
des fichiers cachés du dossier de destination puis publiés en une passe après l'analyse de toutes les sources
(nom déjà réservé ailleurs → `busy`, rien publié ; échec en cours de passe → `workflow_failed` listant les
images publiées et non publiées) ; A et B de même nom : suffixe `.A` / `.B`.

## Worker `serve`

```bash
muxiveo --cli serve [--allow-privileged] [--max-jobs N] [--max-analyses N]
```

JSON-RPC 2.0 sur stdio, **un objet JSON par ligne** UTF-8 (trame ≤ 16 Mio, JSON standard : `NaN` et
`Infinity` refusés ; `id` : texte d'au plus 256 caractères, entier 64 bits ou `null`), pour **un** client :

| Méthode | Paramètres | Résultat |
|---|---|---|
| `server.info` | — | `protocol`, `api_version`, `event_version`, `app_version`, `privileged`, `max_jobs`, `max_analyses` |
| `job.submit` | `operation`, `request` (objet), `base_dir` (absolu, facultatif) | `{"job": "…"}` |
| `job.cancel` | `job` | `{"cancelled": true \| false}` (faux : déjà terminé) |
| `job.get` | `job` | état, horodatages, dernière progression, `result` ou `error` |
| `job.list` | — | `{"jobs": [ … ]}` (en file, en cours, 100 derniers terminés) |
| `server.shutdown` | — | `{}` puis arrêt |

Notifications du worker : `job.event` (événement tel quel) et `server.exiting` (`reason` : `shutdown`,
`update`, `client_gone`). Erreurs : codes JSON-RPC standard (`-32700` JSON illisible, `-32600` requête
invalide ou trame trop volumineuse, `-32601` méthode inconnue, `-32602` paramètres, `-32603` défaut
interne : le worker continue) ; erreur de l'API →
`-32000`, `data` = erreur publique (`code` : `forbidden`, `invalid_request`, `busy`…). Le catalogue
s'obtient par `job.submit` de `schema.get` (`{"version": "api"}`).

```json
{"jsonrpc":"2.0","id":1,"method":"job.submit","params":{"operation":"media.inspect","request":{"inputs":["film.mkv"]},"base_dir":"/media"}}
{"jsonrpc":"2.0","id":1,"result":{"job":"9f…"}}
{"jsonrpc":"2.0","method":"job.event","params":{"v":1,"job":"9f…","seq":1,"type":"state","state":"queued",…}}
```

Garanties : la réponse de `job.submit` précède tout événement du job ; les descripteurs du protocole
sont protégés (toute impression parasite et les sous-processus écrivent sur stderr, stdin des
sous-processus = `os.devnull`) ; écrire ne bloque jamais le worker — un client qui ne lit plus (64 Mio
en attente) ou un pipe fermé est considéré parti : le worker s'arrête. Aucune trame sortante ne dépasse 16 Mio : une réponse trop volumineuse
devient une erreur `-32000` (`response_too_large`), une erreur répétant une très longue valeur du client
est abrégée (même code), un événement trop volumineux devient un avertissement `event_too_large`. Arrêt (`server.shutdown`, fin de stdin, SIGTERM, SIGINT, client parti) : jobs en
file et en cours annulés puis attendus, vidage final borné (5 s). Après une mise à jour installée
(`restart_required`), le worker annonce `server.exiting` (`update`) et s'arrête : le client le relance.

## Appeler Muxiveo depuis un outil local

| Entrée | Quand la choisir |
|---|---|
| `call` | un processus par appel : script de post-traitement, appel ponctuel |
| `serve` en processus enfant | plusieurs jobs, annulation par identifiant, progression en direct ; un worker = un client |
| import Python (`core.service`) | outil Python lancé depuis les sources de Muxiveo |

Partager un même worker entre plusieurs outils ou l'appeler par le réseau relève d'une extension.
Client minimal sans dépendance : [`docs/cli/examples/serve_client.py`](examples/serve_client.py).

### Intégrer en Python

```python
from pathlib import Path

from core.config import AppConfig
from core.service import CallbackSink, ExecutionContext, JobManager, call
from core.service.catalog import CATALOG

# Un appel dans le fil courant (chemins relatifs depuis base_dir).
ctx = ExecutionContext.create(AppConfig(), CallbackSink(print), base_dir=Path("/media"))
result = call(CATALOG, "media.inspect", {"inputs": ["film.mkv"]}, ctx)

# Jobs concurrents : admission, files, annulation, suivi.
manager = JobManager(CATALOG, AppConfig, CallbackSink(lambda event: print(event.to_dict())))
job = manager.submit("media.inspect", {"inputs": ["/media/film.mkv"]})
print(manager.get(job).state)
manager.cancel(job)
manager.shutdown()
```

`ExecutionContext.create` : configuration (instantané), destination des événements (`EventSink` :
`ListSink`, `CallbackSink`…), `cancel`, `overrides` (outils de l'appel), `ports` (services externes
remplaçables : TMDB, réseau), `base_dir`, `allow_privileged`. Une application Qt doit exister
(`QCoreApplication`) ; avec `JobManager`, sa boucle tourne dans le fil principal pendant que les jobs
s'exécutent dans leurs fils (certaines tâches y livrent leur fin), comme dans `serve`.

La destination est appelée depuis le fil qui publie (jamais sous un verrou du cœur) : elle peut rappeler
`get`, `list` ou `cancel` (y compris d'un autre job). Les événements d'un job lui parviennent dans l'ordre
de `seq`, un seul à la fois ; un événement publié pendant la livraison d'un autre événement du même job
est livré juste après, par le fil qui livre ; une destination en échec n'interrompt pas la livraison des
suivants. Un job reçu terminé (`state` final, `result`, `error`) est déjà terminé pour `get`, résultat ou
erreur compris ; il reste consultable au moins jusqu'à la livraison de son état final. Une destination en
échec pendant l'annonce (`queued`) laisse le job connu, en échec ; l'état final est publié même si la
destination refuse l'événement `result` ou `error` qui le précède. `shutdown(timeout)` confie l'arrêt à un
coordinateur (fin des jobs, des annonces et des annulations en cours, livraison de chaque état final) et
l'attend au plus `timeout` s : vrai s'il a fini, faux s'il poursuit seul (destination bloquée) ; appelé
depuis une destination, un rappel d'annulation ou un job, il déclenche l'arrêt sans l'attendre ; un rappel
d'annulation en échec n'empêche ni les autres rappels ni l'annulation des autres jobs (première erreur
relancée à la fin).

## Modèle de sécurité

Le cœur ne confine pas les chemins : une requête lit et écrit partout où l'OS le permet au processus
(comme les sorties du CLI). Il refuse en revanche les redirections (exécutables, réseau, ajouts à la
commande hors de l'encodeur) et les opérations privilégiées non autorisées ; sans autorisation, les
secrets (`metadata.tmdb_api_key`, `metadata.tmdb_bearer_token`) sont masqués par `config.show` / `config.get`
(`********`, `redacted: true`). `--allow-privileged` revient à autoriser l'exécution de n'importe quel programme
(ex. `config.set` d'un chemin d'outil) : à réserver à un client local de confiance. **Toute exposition au-delà
d'un client local de confiance** (réseau, utilisateurs multiples) exige d'isoler le worker par l'OS :
utilisateur dédié, conteneur, dossiers montés — rôle d'une extension, avec authentification et TLS.

## Synchro des sous-titres (`sync.scan`)

Sous-titre ↔ sous-titre (texte, PGS, VobSub) : **appariement réplique par réplique** (texte ; indices neutres entre
langues différentes ou entre image et texte ; empreintes entre deux pistes image), rapport de cadence évalué d'abord (conversion des vidéos prioritaire si `cadence_auto`), coupes et
silences placés là où aucune réplique n'est coupée ; corrélation historique en repli (piste image : activité de ses
états d'écran). Référence audio : corrélation acoustique, inchangée (piste image : intervalles de ses états
d'écran). Mêmes règles que le Synchro Studio, le clic droit du panneau Conteneur, les jobs
(`sources[i].sync`, `--auto-sync-all` : paire audio ↔ audio d'abord, puis sous-titre ↔ sous-titre, puis audio →
sous-titre) et Hybrid.

- `stream_ref` / `stream_target` omis (≠ explicites) : `0:a:0` pour le type `audio` ; type `auto` : premier
  sous-titre d'un `.sup` / `.idx`, `0:a:0` d'un média avec audio, sinon premier sous-titre éligible ; type
  `subtitle` : cible = premier sous-titre texte, sinon premier PGS / VobSub ; référence = sous-titre de la langue de
  la cible (de sa nature d'abord : texte ou image), sinon premier sous-titre éligible, sinon premier audio. Sélecteur donné : espaces et « ? » final retirés (flux toujours obligatoire), index
  nu préfixé de l'entrée (`1?` = `0:1`). Refusés avant lecture (`validation`) : un sous-titre désigné explicitement
  hors des codecs de la synchro automatique (texte, PGS, VobSub : image DVB, autre codec ou codec inconnu refusés) ; un flux de nature
  inattendue (vidéo, cible audio en type `subtitle`, sous-titre en type `audio`, référence sous-titre d'une cible
  audio) ; un sélecteur donné vide, dont le premier élément est un index non décimal (`0x8`, `010` : écrire `0:8`)
  ou finit par `??` (« ? » seul : vide), qui ne désigne aucun flux ou plusieurs ; aucun flux convenable pour un
  sélecteur omis ; type imposé par le préfixe du sélecteur (`0:v:0`, `0:t:0`) contrôlé avant toute sonde. Sélecteur
  donné que la sonde ne peut établir (FFprobe en échec ou délai dépassé) : `workflow_failed`, aucune lecture ;
  référence et cible dans un même fichier (liens physiques et copie `BACKUP` d'une playlist du même disque compris)
  : fichier texte ou sélecteurs égaux une fois normalisés refusés sans sonde, sinon les deux flux effectifs (donnés
  ou par défaut) doivent être établis par la sonde (ni absents, ni ambigus) et distincts.
- Résultat : `calibration` et, pour une mesure sous-titre ↔ sous-titre, `subtitle_match` (méthode `text` |
  `ocr` | `layout` | `image` | `correlation`, couples, écart médian, `review_zones`, confiance mesurée, provenance de la cadence) ;
  champ **omis** (jamais `null`) sinon. Le CLI écrit toujours la seule calibration sur stdout et dans
  `--output-json` ; l'enveloppe du mode `events` porte le résultat complet.
- Jonction sans position sûre : avertissement `sync_unverified` (`kind: junctions`, `zones`), calibration
  appliquée ; `reject_coherent_sync` la refuse (`workflow_failed`). Zones sur l'axe de sortie de la mesure
  (chronologie de la référence mesurée, avant sa propre synchro), comme les zones de l'audio.

## Répliques et comparaison de sous-titres (`subtitle.cues`, `sync.subtitle_compare`)

Données du mode sous-titres du Synchro Studio, pour un client graphique. Temps en millisecondes sur l'axe source
de chaque piste (sa lecture par FFmpeg sans `-copyts`) ; une réplique est désignée par son rang dans la piste (`id`
de `subtitle.cues`, rangs des couples), commun aux deux opérations. Pistes texte (SRT, WebVTT, ASS, fichier ou piste
d'un média) et image PGS / VobSub (`.sup`, `.idx`, piste d'un média : états d'écran) ; autre sous-titre image :
`validation` ; FFmpeg ou FFprobe introuvable : `tool_missing`.
File `analysis`. `codec` : celui de la piste lue (jamais le format intermédiaire du repli FFmpeg).

- OCR des sous-titres image (`ocr` : `auto` | `off` ; défaut `auto` pour `sync.scan` et `sync.subtitle_compare`,
  `off` pour `subtitle.cues` ; CLI `--no-ocr`, `subtitle-cues --ocr`) : texte reconnu par l'extension OCR, apparié
  comme un texte (méthode `ocr`) ; sans extension, langue sans modèle (`und` compris) ou réglage `[plugins]
  ocr_enabled` faux : appariement par empreinte, avertissement « OCR inactif (motif) ». Moteur chargé une fois par
  opération.
- `subtitle.cues` : `input`, `stream` facultatif (omis : premier sous-titre texte, sinon premier PGS / VobSub) ;
  résultat : flux lu, codec, langue, lecteur (`file`, `matroska-cues`, `matroska`, `ffmpeg`, `sup`), répliques
  (`id`, `start_ms`, `end_ms`, `text`, `lines`, `position` `bottom` | `top` | `free`, `italic` = toutes les lignes
  visibles en italique, `forced`). Piste image : une réplique par état d'écran, `text` reconnu par OCR (`ocr:
  auto`) sinon null, `lines` (vides sans OCR),
  `image_id` (même image ⇒ même clé), `line_count` et `box` (x, y, largeur, hauteur en pixels du plan) si l'image
  est lue, `plane` du résultat ; état resté ouvert : fin d'observation finie (durée du média, sinon début + 5 s).
- `subtitle.export_images` (`mutating`, CLI `subtitle-cues --images DOSSIER [--force]`) : `input`, `output_dir`
  (créé au besoin), `stream` facultatif (omis : premier PGS / VobSub ; piste texte : `validation`), `force` ; un PNG
  RGBA par état d'écran affiché (`<id>.png`, `id` de `subtitle.cues`, zone visible), résultat : `images` (`id`,
  instants, `file`, `x`, `y`, `width`, `height`), `plane`. Sans `force`, tout PNG déjà présent est refusé avant la
  première écriture (`output_exists`), puis chaque PNG est publié sans remplacement sous réservation (`busy` si un
  autre écrivain le tient, `output_exists` s'il apparaît entre-temps) ; annulation vérifiée entre deux PNG :
  `cancelled`, PNG déjà écrits listés dans `details`.
- `sync.subtitle_compare` : `ref`, `target`, `stream_ref` / `stream_target` (règles de `sync.scan --type
  subtitle`, les deux flux doivent être des sous-titres éligibles : texte, PGS, VobSub, paires mixtes comprises ;
  méthode et couples `image` entre deux pistes image).
  - Sans `calibration` : **mesure libre** (`mode: free`), mêmes calculs que `sync.scan` sous-titre ↔ sous-titre
    et que « Synchro sous-titres » du studio : `detect_cuts`, `cadence` (`video` | `candidate` | `off` |
    `explicit` avec `cadence_reference_fps` et `cadence_target_fps` ; défaut : réglage `[sync]`),
    `cadence_method` ; résultat relatif à la référence brute, `confidence`, `cadence_provenance`, `review_zones`.
  - Avec `calibration` (et `reference_calibration` facultative : position de la référence, mode absolu du Hybrid
    Studio) : **rien n'est mesuré** (`mode: calibrated`) ; couples cherchés à ±2 s des positions que donnent les
    calibrations, écarts sous elles (« Réapparier » du studio) ; `removed_reference` / `removed_target` : répliques
    que leur calibration ne joue plus. Options de cadence (`cadence`, `cadence_*_fps`, `cadence_method`) refusées
    (`invalid_request`) : la calibration porte la sienne. Calibration qui place des répliques ou ses jonctions
    au-delà de ±10¹⁰ ms (≈ 115 jours : la milliseconde n'y serait plus exacte) : `invalid_request`.
  - Couples : rangs `reference` / `target` (groupes 1↔2 et 2↔1), `delta_start_ms` / `delta_end_ms` (cible placée
    moins référence placée), `score`, `kind` ; `median_delta_ms` (null sans couple).

## Retouches des répliques (`subtitle_edits`)

Document d'une piste de sous-titres texte, PGS ou VobSub, dans un job (`tracks[].subtitle_edits`) ou une extraction
(`media.extract`, `items[].subtitle_edits` ; CLI `extract --subtitle-edits`). Instants en millisecondes sur l'axe de la
piste d'origine, celui de `subtitle.cues` ; les retouches sont faites avant toute synchro. Schéma fermé, publié avec
celui du job.

```json
{"version": 1, "groups": [
  {"origins": [{"sign": "bonjour", "starts_ms": [1000], "end_ms": 3500}],
   "results": [{"first": 0, "last": 0, "text": "Bonjour !"}]},
  {"origins": [{"sign": "deux", "starts_ms": [4000]}], "results": []}
]}
```

- `origins` : répliques du fichier, retrouvées par leur signe (lettres et chiffres du texte en minuscules ;
  `image:<image_id>` pour une piste image) et leur début, à 20 ms près ; `start_ms` / `end_ms` : bornes retouchées.
- `results` : répliques écrites à la place, tirées des origines de rang `first` à `last` (plusieurs résultats :
  scission ; plusieurs origines : fusion ; aucun : suppression) ; `text`, `start_ms`, `end_ms`, `top` : valeurs changées
  seulement.
- Piste gardée en image : horaires et suppressions seuls. Réplique introuvable ou retouche sans effet : avertissement
  horodaté, le reste est écrit. Extraction dont plus aucune réplique ne reste : `workflow_failed`, rien n'est écrit.

## Versions et compatibilité

`api_version` (catalogue), `event_version` (événements) et `protocol` (`serve`) : un ajout compatible
(opération, champ, code d'avertissement ou d'erreur) ne change pas la version ; un retrait ou un
changement de sens l'incrémente. Les clients ignorent les champs et codes inconnus.

## Limites

Hors périmètre du cœur, prévu pour une extension : transport réseau, authentification, TLS,
transfert de fichiers, persistance des jobs, clients multiples, OpenAPI généré depuis le catalogue.
`app.update_install` en mode `scheduled` (installeur, échange de dossiers) attend la fin du processus.
Les opérations sans interface n'ouvrent aucune fenêtre ; les choix interactifs de l'interface sont des
champs explicites des requêtes, refusés par défaut (ex. `accept_dovi_nvenc_crop`, `confirm`).
