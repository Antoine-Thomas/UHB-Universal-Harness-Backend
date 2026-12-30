# Roadmap UHB — Visual Orchestrator (VS)

**Statut : PLANNED.** Spécification technique UH/UHB finalisée ; audit d'intégration VS-0
réalisé en lecture seule le 2026-12-23 (rapport d'audit hors dépôt, dossier
`UH_AUDIT_AMELIORATIONS` ; la roadmap UH porte la section « VS — UH Visual Studio »). Aucun
code VS n'existe à ce jour : ce fichier inscrit le chantier, il n'annonce aucune livraison.
Le prérequis réseau de VS-1/VS-2 est désormais livré par PR #38 (`5e1ef36`) ; VS-1 à VS-7
restent planifiés et aucune validation fonctionnelle Visual Skills n'est revendiquée.

UH Visual Studio est un sous-système de production visuelle, indépendant de P0-5 : UH pilote
l'expérience (créer, retoucher, galerie, voix), **UHB contrôle les permissions,
l'orchestration et l'exécution**. UHB ne charge jamais un modèle de diffusion dans son propre
processus : chaque moteur tourne comme service séparé, joint par un adaptateur.

## Décisions validées

- **Moteur BOTH** : local et distant, routage automatique fail-closed.
- **Matériel MIXED** : détection CPU / NVIDIA / AMD / capacité distante.
- **Fournisseurs MULTIPLE** : ComfyUI local en référence, AUTOMATIC1111 en compatibilité,
  fal et Replicate candidats distants — derrière un contrat `ImageProvider` unique
  (`health`, `capabilities`, `submit`, `get_job`, `cancel`, `fetch_outputs`). Aucun
  identifiant fournisseur (`prompt_id`, id de prédiction) ne sort vers UH.
- **Stockage CUSTOM** : bibliothèque configurable hors `~/.uhb/runs`.
- **Fonctionnalités FULL** : créer, img2img, inpainting, outpainting, upscale, variantes,
  galerie.
- **Matplotlib reste hors VS** : les graphiques techniques restent dans `execute_code`.

## Périmètre UHB

| Domaine | Contenu |
| --- | --- |
| Outils | déclaration `generate_image` (opérations `generate`, `edit`, `inpaint`, `outpaint`, `upscale`, `variation`) au catalogue unique `ToolSpec` (`uhb/tools/catalog.py`), avec `required_permissions` à trancher |
| Permissions | **un seul axe existe aujourd'hui** : la liste `tools` du mode (`uhb/hub/modes/profiles/*.json`). Le lot VS-2 doit choisir : modes seuls (recommandé), ou second axe `required_permissions` assumé et testé des deux côtés |
| Registre | fournisseurs déclarés dans `uhb/config.yaml` (`visual.providers`) : `type`, `enabled`, `endpoint`, `credential_ref` ; aucun secret dans ce fichier |
| Routage | ordre strict : permission → confidentialité/destination → compatibilité fonctionnelle → santé → capacité matérielle ou quota → budget → délai. Jamais de bascule d'une image privée vers le cloud sans autorisation explicite |
| Jobs | cycle `queued / running / completed / failed / cancelled` distinct de `uhb/runs.py` (recommandé), avec `job_id` stable, annulation propagée, reprise après redémarrage, `GET` d'état pour la page qui a perdu le flux |
| Adaptateurs | `providers/comfyui.py` (VS-1), `providers/fal.py` et `providers/replicate.py` (VS-2), `providers/a1111.py` (VS-6) |
| Stockage | bibliothèque configurable, index, SHA-256, intégrité, déplacement transactionnel |
| Réseau | liste blanche d'hôtes, garde SSRF, aucune URL libre transmise au moteur |
| Secrets | références `credential_ref`, jamais en clair dans la config, les logs ou les transcripts |
| Événements | progression exposée à UH (`visual.job.queued/started/progress/completed/failed/cancelled`, `visual.artifact.created`) sans casser le flux SSE existant ni la reprise par `GET` |
| Contrat de fil | ajouts mineurs uniquement (`WIRE` 1.x) ; `APPROVAL_POLICY = 2` inchangé |

## Réutilisation imposée par VS-0

- `uhb/core/memory_envelope.py` : sonde de VRAM libre (`detect_free_vram_mb`) et estimation
  du besoin (`estimate_required_vram_mb`), ancrages mesurés sur RTX 3070 Ti 8 Go
  (`uhb/tests/test_vram_routing.py`). Détection matérielle = **extension** de l'existant —
  `uh/hardware.py` côté UH, ce module côté UHB — jamais un second détecteur.
- `uhb/runs.py` : modèle de manifeste, archive `~/.uhb/brain-runs.git`, `index.jsonl`,
  restauration — à ne pas confondre avec les jobs visuels.
- `uhb/tools/catalog.py` : une seule définition par outil, jamais de seconde description.
- `uhb/entrypoints/server.py` : serveur `BaseHTTPRequestHandler` sans framework ; les routes
  `/visual/*` s'ajoutent en branches explicites.
- `uhb/core/router.py` et `uhb/hub/modes/` : la politique de modes reste la source des
  permissions.

## Prérequis avant VS-1 et VS-2

Le lot « surface réseau » UHB (audit du 2026-12-24) est **livré par PR #38** (fusion
`5e1ef36`, 2026-12-24) : il refuse `Origin: null` sur tous les POST et valide l'en-tête
`Host`. Le prérequis réseau est donc satisfait ; les routes `/visual/*` et les adaptateurs
fal et Replicate restent néanmoins non implémentés et non validés : VS-1 à VS-7 demeurent
PLANNED, aucune route `/visual/*` n'est exposée et aucun adaptateur distant n'est activé à
ce jour.

## Lots UHB

| Lot | Contenu UHB | Estimation |
| --- | --- | --- |
| **VS-0** | Audit d'intégration (lecture seule) — réalisé 2026-12-23 | 1–2 j |
| **VS-1** | Contrat `ImageProvider`, registre minimal, adaptateur ComfyUI, job asynchrone, sortie normalisée | 3–5 j |
| **VS-2** | Adaptateurs fal et Replicate, gestion des secrets, routage local/cloud, quotas et budget | 4–6 j |
| **VS-3** | Bibliothèque de stockage CUSTOM, index, intégrité, reprise | 3–5 j |
| **VS-5** | Opérations de retouche (masque, inpaint, outpaint, upscale, variantes) | 5–8 j |
| **VS-6** | Adaptateur AUTOMATIC1111, tests sécurité (SSRF, chemins, webhooks), tests de charge et d'annulation, docs | 3–5 j |

VS-4 (interface) et VS-7 (voix ↔ visuels) sont portés par UH ; UHB n'y contribue que par le
contrat d'événements et l'état des jobs. UH et UHB se livrent **séparément**, avec une
compatibilité publiée dans `GET /status` (contrat `uh-uhb`).

## Points ouverts (issus de VS-0)

1. Permissions : modes seuls ou second axe — décision avant VS-2.
2. Jobs visuels : module distinct ou extension du manifeste de run — décision avant VS-1.
3. Stockage : racine configurable, indépendante de `~/.uhb/runs` et de `$UH_HOME`.
4. Faits externes non vérifiés : API ComfyUI / Comfy API v2, fal, Replicate, licences des
   modèles — à confronter à la documentation officielle en VS-1/VS-2.
5. Matériel de référence 8 Go : premier profil `local_limited`.

## Cycle de livraison obligatoire (par lot)

Worktree dédié → tests rouges puis verts → revue du diff → ruff, format, mypy → suite
complète selon périmètre → **GO commit** → **GO push** → PR autorisée → CI complète et revue
→ **GO merge** → roadmap et changelog à jour. Aucun lot « terminé » avant merge et
validation ; une PR ouverte n'est pas une livraison ; aucun changement de version ni
publication sans GO distinct.
