# Notes de version / Release Notes — Muxiveo v5.2.1

* [Français](#version-française)
* [English](#english-version)

---

<a name="version-française"></a>
# Version Française

*Modifications depuis la version v5.2.0.*

---

## Correctifs

* **Interpolation : un encodage terminé n'est plus perdu par un plantage du moteur à sa fermeture.** Avec l'interpolation hybride et le flux optique NVIDIA actif, le moteur muxiveo-rife 1.15.0 pouvait s'arrêter brutalement (`free(): double free detected`) **après** avoir livré toutes les images, quand la dernière paire du film est une image fixe : l'encodeur avait tout encodé, mais le job échouait et demandait un réencodage complet. La cause est corrigée dans muxiveo-rife 1.15.1 (version préinstallée des paquets all-inclusive, mise à jour automatique de l'extension). En complément, Muxiveo ne fait plus échouer un encodage quand le moteur s'arrête anormalement après avoir annoncé la fin de son traitement (`done … exit=0`, sortie déjà vidée) : un avertissement est inscrit au journal, l'encodeur et le contrôle du nombre d'images restent juges. Les codes d'erreur propres du moteur restent des échecs.
* **Encodage HDR10 : métadonnées Colour du conteneur complètes pour une piste HEVC réencodée.** Le bloc Colour Matroska (MasteringMetadata, MaxCLL / MaxFALL) d'une piste HEVC réencodée est désormais lu dans les SEI MDCV / CLL de sa première image, à l'assemblage natif comme après une injection de métadonnées. Les images passées par le moteur MVO (interpolation, débruitage MVO-R2) arrivent sans métadonnées HDR statiques : le conteneur était jusqu'ici écrit sans écran de mastering ni MaxCLL / MaxFALL, alors que le flux vidéo les portait.
* **Barre d'opération : un message d'échec ne masque plus la fenêtre.** Après un échec, la barre d'opération affichait la sortie complète de l'outil (commande et dizaines de lignes de diagnostic) et grandissait jusqu'à recouvrir la page. Elle n'affiche plus que la première ligne, raccourcie à la largeur disponible ; le message complet reste en info-bulle et le détail dans le journal d'exécution.

---
---

<a name="english-version"></a>
# English Version

*Changes since v5.2.0.*

---

## Fixes

* **Interpolation: a finished encode is no longer lost when the engine crashes on exit.** With hybrid interpolation and NVIDIA optical flow active, the muxiveo-rife 1.15.0 engine could abort (`free(): double free detected`) **after** delivering every frame, when the last pair of the movie is a still frame: the encoder had encoded everything, yet the job failed and required a full re-encode. The root cause is fixed in muxiveo-rife 1.15.1 (preinstalled in the all-inclusive packages, delivered by the extension auto-update). In addition, Muxiveo no longer fails an encode when the engine stops abnormally after announcing the end of its processing (`done … exit=0`, output already flushed): a warning is logged, and the encoder and the frame-count check remain the judges. The engine's own error codes are still failures.
* **HDR10 encoding: complete container Colour metadata for a re-encoded HEVC track.** The Matroska Colour element (MasteringMetadata, MaxCLL / MaxFALL) of a re-encoded HEVC track is now read from the MDCV / CLL SEI of its first frame, both in native assembly and after metadata injection. Frames passed through the MVO engine (interpolation, MVO-R2 denoising) arrive without static HDR metadata: the container was previously written without mastering display or MaxCLL / MaxFALL, although the video stream carried them.
* **Operation bar: a failure message no longer covers the window.** After a failure, the operation bar showed the tool's full output (command and dozens of diagnostic lines) and grew until it covered the page. It now shows only the first line, shortened to the available width; the full message stays in the tooltip and the details in the execution log.
