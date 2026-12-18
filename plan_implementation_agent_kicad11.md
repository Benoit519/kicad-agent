# Plan d'implémentation --- Agent IA pour KiCad 11

**Version :** 1.0\
**Date :** décembre 2026\
**Objectif :** concevoir une application indépendante de KiCad
permettant de piloter l'édition de schémas et de PCB en langage naturel,
avec LangGraph, un LLM accessible via Copilot SDK et une couche d'outils
contrôlés.

------------------------------------------------------------------------

## 1. Vision et principes d'architecture

L'application doit permettre à un utilisateur de dialoguer avec un agent
qui comprend le projet KiCad courant, propose des modifications, les
applique après validation lorsque nécessaire, puis vérifie le résultat.

### Principes directeurs

1.  **Le LLM ne modifie jamais directement les fichiers KiCad.** Toute
    action passe par des opérations métier validées.
2.  **Séparer lecture, planification et exécution.** L'agent doit
    pouvoir analyser et proposer sans toucher au projet.
3.  **Privilégier les interfaces officielles de KiCad 11.** Vérifier
    précisément la couverture de l'IPC API pour chaque opération
    envisagée.
4.  **Rendre les opérations traçables et réversibles.** Sauvegarde,
    journal d'opérations, validation et rollback.
5.  **Ne pas utiliser le RAG pour remplacer les données du projet.**
    L'état réel du schéma et du PCB est lu dans KiCad ; le RAG apporte
    les connaissances documentaires.
6.  **Garder les fournisseurs interchangeables.** Copilot SDK est isolé
    derrière une interface LLM.
7.  **Commencer par un MVP en lecture seule**, puis ajouter les
    modifications du schéma et enfin celles du PCB.

### Architecture cible

``` text
┌──────────────────────────────────────────────────────────┐
│ Interface desktop / web                                  │
│ Chat • Projet • Prévisualisation • Approbations • Logs   │
└───────────────────────────┬──────────────────────────────┘
                            │ API
┌───────────────────────────▼──────────────────────────────┐
│ Backend Python / FastAPI                                 │
│                                                          │
│  ┌────────────────────────────────────────────────────┐  │
│  │ LangGraph                                          │  │
│  │ Supervisor • analyse • plan • approbation • audit │  │
│  └──────────────┬─────────────────────┬───────────────┘  │
│                 │                     │                  │
│       ┌─────────▼────────┐   ┌────────▼─────────────┐    │
│       │ LLM Provider     │   │ Knowledge services  │    │
│       │ Copilot SDK      │   │ RAG + SQL + règles   │    │
│       └──────────────────┘   └──────────────────────┘    │
│                 │                                        │
│       ┌─────────▼────────────────────────────────────┐   │
│       │ Catalogue d’outils métier KiCad              │   │
│       │ Lecture • schéma • PCB • validation • export │   │
│       └────────────────────────┬─────────────────────┘   │
└────────────────────────────────┼────────────────────────┘
                                 │
                    ┌────────────▼────────────┐
                    │ KiCad 11                │
                    │ IPC API / kicad-python  │
                    │ kicad-cli               │
                    └─────────────────────────┘
```

------------------------------------------------------------------------

## 2. Stack technique proposée

  -----------------------------------------------------------------------
  Domaine                 Choix initial           Remarque
  ----------------------- ----------------------- -----------------------
  Langage backend         Python                  Logique métier et
                                                  intégration KiCad

  API backend             FastAPI                 Communication avec
                                                  l'interface

  Orchestration           LangGraph               État, transitions,
                                                  approbations et reprise

  LLM                     Copilot SDK             Derrière une interface
                                                  `LLMProvider`

  Interface               React + Tauri ou        Choisir selon les
                          PySide6                 compétences et besoins
                                                  UX

  Intégration KiCad       `kicad-python` / IPC    Vérifier les opérations
                          API                     disponibles dans KiCad
                                                  11

  CLI                     `kicad-cli`             ERC, DRC, exports et
                                                  automatisations
                                                  supportées

  Validation des entrées  Pydantic                Schémas d'arguments
                                                  stricts

  Base relationnelle      SQLite au MVP,          Projets, opérations,
                          PostgreSQL ensuite      composants, métadonnées

  Vector store            Qdrant                  Recherche documentaire
                                                  hybride

  Indexation              Python + parseurs       Pipeline d'ingestion
                          PDF/HTML/Markdown       versionné

  Observabilité           Logs structurés +       LangSmith en option
                          OpenTelemetry           

  Tests                   pytest                  Unitaires, intégration
                                                  et tests de
                                                  non-régression
  -----------------------------------------------------------------------

### Décision technique à prendre en début de projet

Avant de figer l'adaptateur KiCad, réaliser un prototype sur une
installation réelle de KiCad 11 afin de vérifier : - le démarrage et la
connexion à l'IPC API ; - l'accès au schéma et au PCB ; - la lecture des
symboles, broches, nets et empreintes ; - les opérations de modification
réellement exposées ; - le fonctionnement en mode graphique et, si
nécessaire, headless ; - les limites de concurrence et de cycle de vie
du serveur API.

Ne pas supposer que toutes les opérations de l'éditeur graphique sont
exposées par l'IPC API. Les fonctions absentes devront être traitées par
une stratégie dédiée, sans automatisation GUI par défaut.

------------------------------------------------------------------------

## 3. Organisation du dépôt

Proposition de monorepo :

``` text
kicad-ai/
├── apps/
│   ├── desktop/                  # Interface React/Tauri ou PySide6
│   └── api/                      # Application FastAPI
├── packages/
│   ├── agent/
│   │   ├── graph.py              # Graphe LangGraph
│   │   ├── state.py              # État partagé
│   │   ├── nodes/                # Nœuds du workflow
│   │   └── prompts/              # Instructions versionnées
│   ├── llm/
│   │   ├── base.py               # Interface LLMProvider
│   │   └── copilot_provider.py   # Adaptateur Copilot SDK
│   ├── kicad/
│   │   ├── adapter.py            # Interface abstraite
│   │   ├── ipc_adapter.py        # Adaptateur IPC
│   │   ├── cli.py                # Intégration kicad-cli
│   │   ├── readers/              # Extraction de contexte
│   │   └── capabilities.py       # Matrice des capacités disponibles
│   ├── tools/
│   │   ├── schemas/              # Modèles Pydantic
│   │   ├── project.py
│   │   ├── schematic.py
│   │   ├── pcb.py
│   │   ├── validation.py
│   │   └── registry.py
│   ├── knowledge/
│   │   ├── ingestion/            # Import et extraction documentaire
│   │   ├── retrieval/            # Recherche hybride
│   │   ├── metadata.py
│   │   └── sources.py
│   ├── domain/
│   │   ├── project_context.py
│   │   ├── operations.py
│   │   └── design_rules.py
│   └── storage/
│       ├── database.py
│       ├── snapshots.py
│       └── operation_log.py
├── data/
│   ├── knowledge_sources/        # Sources originales, hors dépôt si volumineuses
│   └── fixtures/                 # Petits projets de test
├── tests/
│   ├── unit/
│   ├── integration/
│   └── fixtures/
├── docs/
│   ├── architecture.md
│   ├── tool-catalog.md
│   ├── kicad-capabilities.md
│   └── decisions/
├── scripts/
├── .env.example
├── pyproject.toml
└── README.md
```

Les projets KiCad de l'utilisateur et les datasheets propriétaires ne
doivent pas être versionnés par défaut dans le dépôt applicatif.

------------------------------------------------------------------------

## 4. Modèle de données central

Le backend doit construire une représentation structurée du projet. Elle
sert au raisonnement de l'agent et aux outils, mais ne remplace jamais
les données sources de KiCad.

### `ProjectContext`

Champs recommandés :

-   `project_id`
-   `project_path`
-   `kicad_version`
-   `last_indexed_at`
-   `schematic_summary`
-   `pcb_summary`
-   `components`
-   `symbols`
-   `footprints`
-   `nets`
-   `pins`
-   `power_domains`
-   `hierarchy`
-   `board_outline`
-   `layers`
-   `design_rules`
-   `erc_summary`
-   `drc_summary`

### Identifiants

Utiliser autant que possible les UUID stables de KiCad pour référencer
les objets. Les références comme `R12` ou `U3` sont utiles à
l'utilisateur, mais peuvent changer lors d'une annotation.

### Fraîcheur du contexte

Chaque extraction doit être associée à une date et à une
empreinte/version du projet. Avant une opération d'écriture, vérifier
que le projet n'a pas changé depuis l'analyse. En cas de divergence,
recharger le contexte et recalculer le plan.

------------------------------------------------------------------------

## 5. Catalogue initial d'opérations

Chaque outil possède : - un nom stable ; - une description précise
destinée au modèle ; - un schéma Pydantic ; - des préconditions ; - des
contrôles de sécurité ; - une fonction d'exécution ; - un résultat
structuré ; - un niveau de risque ; - une possibilité de simulation
(`dry_run`) lorsque c'est pertinent.

### Niveau 1 --- Lecture seule

  Outil                     Fonction
  ------------------------- -----------------------------------
  `open_project`            Ouvrir ou attacher un projet
  `get_project_info`        Version, fichiers et métadonnées
  `get_schematic_summary`   Résumé du schéma
  `get_pcb_summary`         Résumé du PCB
  `list_components`         Liste des composants
  `get_component_details`   Détails d'un symbole ou footprint
  `list_nets`               Liste des nets
  `get_net_connections`     Connexions d'un net
  `get_component_pins`      Broches et fonctions
  `get_unconnected_pins`    Broches non connectées
  `list_footprints`         Empreintes du PCB
  `get_unrouted_nets`       Connexions non routées
  `get_board_layers`        Couches disponibles
  `get_design_rules`        Contraintes du projet

### Niveau 2 --- Validation et export

  Outil                     Fonction
  ------------------------- ---------------------------------------
  `run_erc`                 Lancer l'ERC
  `get_erc_results`         Lire les résultats ERC
  `run_drc`                 Lancer le DRC
  `get_drc_results`         Lire les résultats DRC
  `compare_schematic_pcb`   Vérifier la cohérence schéma/PCB
  `generate_bom`            Générer une nomenclature
  `export_schematic_pdf`    Exporter le schéma
  `export_gerbers`          Générer les Gerbers après approbation

### Niveau 3 --- Écriture schématique

À implémenter après validation du socle de lecture :

-   `add_component`
-   `remove_component`
-   `move_component`
-   `rotate_component`
-   `change_component_value`
-   `add_wire`
-   `remove_wire`
-   `connect_pins`
-   `add_net_label`
-   `add_global_label`
-   `add_power_symbol`
-   `add_no_connect`
-   `annotate_schematic`

### Niveau 4 --- Écriture PCB

-   `add_footprint`
-   `remove_footprint`
-   `move_footprint`
-   `rotate_footprint`
-   `change_footprint`
-   `add_track`
-   `remove_track`
-   `add_via`
-   `add_copper_zone`
-   `fill_zones`
-   `change_track_width`
-   `set_net_class`

Le routage automatique avancé, les paires différentielles et
l'optimisation de placement sont hors du premier MVP.

### Outils métier de plus haut niveau

Après stabilisation des primitives, ajouter des opérations composées : -
`add_voltage_regulator` - `add_decoupling_network` -
`add_pullup_resistor` - `add_led_indicator` - `add_connector_interface`

Ces opérations doivent utiliser les primitives validées, consulter les
règles pertinentes et produire un plan explicite avant exécution.

------------------------------------------------------------------------

## 6. Workflow LangGraph

### Graphe cible

``` text
START
  |
  v
classify_request
  |
  v
load_project_context
  |
  v
decide_knowledge_needed
  |                 \
  |                  \--> retrieve_knowledge
  |                            |
  +----------------------------+
  |
  v
build_plan
  |
  v
validate_plan
  |
  +---- plan invalide ----> ask_clarification
  |
  v
approval_required?
  |             \
  oui            non (lecture seule / politique autorisée)
  |               |
  v               |
human_approval    |
  |               |
  +---------------+
  |
  v
create_snapshot
  |
  v
execute_operations
  |
  v
run_checks
  |
  v
evaluate_results
  |             \
  succès         échec
  |               |
  v               v
commit_log       rollback_or_recovery
  |               |
  +-------+-------+
          |
          v
   summarize_to_user
          |
         END
```

### État LangGraph

``` python
from typing import TypedDict, Any

class AgentState(TypedDict):
    project_id: str
    project_path: str
    user_request: str

    intent: str
    project_context: dict[str, Any]
    retrieved_documents: list[dict[str, Any]]

    execution_plan: list[dict[str, Any]]
    validation_errors: list[str]
    requires_approval: bool
    approval_status: str

    snapshot_id: str | None
    execution_results: list[dict[str, Any]]
    verification_results: dict[str, Any]

    messages: list[dict[str, Any]]
```

Utiliser les mécanismes de checkpoint et d'interruption de LangGraph
pour les approbations humaines. Les opérations d'écriture doivent être
idempotentes ou protégées contre une double exécution lors d'une reprise
du graphe.

### Rôles d'agents

Pour le MVP, préférer un seul graphe avec des nœuds spécialisés plutôt
que plusieurs agents autonomes : - `Supervisor` : interprète et route la
demande ; - `ProjectAnalyzer` : lit le projet ; - `KnowledgeRetriever` :
recherche les sources pertinentes ; - `Planner` : produit un plan
structuré ; - `Executor` : appelle les outils autorisés ; - `Verifier` :
lance les contrôles et compare le résultat.

La séparation en agents autonomes pourra être évaluée plus tard, si elle
apporte un bénéfice mesurable.

------------------------------------------------------------------------

## 7. Intégration Copilot SDK

Créer une interface interne indépendante du SDK :

``` python
from typing import Protocol, Any

class LLMProvider(Protocol):
    async def generate(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        ...
```

L'adaptateur Copilot SDK se charge de : - créer et fermer les sessions
; - transmettre les messages ; - gérer les réponses et erreurs ; -
traduire les appels d'outils dans le format interne ; - appliquer les
délais d'attente et les limites ; - tracer les identifiants de session
sans exposer de secrets.

**Point de validation préalable :** vérifier la compatibilité réelle du
SDK avec le flux d'orchestration choisi. Si le SDK impose son propre
cycle agentique, ne pas lui confier en parallèle la même orchestration
que LangGraph. Le choix recommandé est LangGraph maître du workflow et
Copilot SDK encapsulé comme fournisseur de modèle, sous réserve que le
SDK permette ce mode d'utilisation. Sinon, définir une intégration
adaptée ou choisir un backend LLM compatible avec l'interface attendue.

Ne jamais placer de jeton Copilot dans le frontend, les prompts, les
journaux ou les fichiers de projet.

------------------------------------------------------------------------

## 8. Plan RAG et base de connaissances

### 8.1 Collections documentaires

  -----------------------------------------------------------------------
  Collection              Contenu                 Utilité
  ----------------------- ----------------------- -----------------------
  `kicad_docs`            Documentation KiCad 11, Développement et
                          IPC API, formats        manipulation

  `datasheets`            Datasheets fabricants   Caractéristiques et
                                                  circuits d'application

  `electronics`           Connaissances générales Choix et
                          d'électronique          dimensionnement

  `pcb_design`            Routage, placement,     Conception PCB
                          CEM, fabrication        

  `reference_designs`     Projets et              Réutilisation de
                          sous-circuits de        conceptions
                          référence               

  `design_rules`          Conventions et règles   Personnalisation
                          projet                  
  -----------------------------------------------------------------------

Les composants doivent également être décrits dans une base structurée
relationnelle ; le vector store ne doit pas être leur unique source de
vérité.

### 8.2 Sources prioritaires

1.  Documentation officielle KiCad 11 et documentation de l'IPC API.
2.  Datasheets officielles des composants réellement utilisés.
3.  Notes d'application et guides de layout des fabricants.
4.  Guides de conception PCB et documents techniques fiables.
5.  Projets de référence dont la provenance et la licence sont connues.
6.  Conventions de conception propres à l'utilisateur.

Éviter de collecter massivement des documents de provenance incertaine.
Vérifier les licences et droits d'utilisation avant d'indexer ou de
redistribuer les documents.

### 8.3 Pipeline d'ingestion

``` text
Source documentaire
       |
       v
Téléchargement / import contrôlé
       |
       v
Extraction texte, tableaux, images utiles
       |
       v
Nettoyage et normalisation
       |
       v
Découpage par structure sémantique
       |
       v
Ajout des métadonnées et références de pages
       |
       v
Embeddings
       |
       v
Qdrant
       |
       v
Tests de recherche et contrôle qualité
```

Éviter le découpage uniquement par nombre fixe de caractères. Utiliser
les titres, sections, tableaux et pages. Pour les datasheets, préserver
les tableaux et leur unité, les conditions de mesure et les notes
associées.

### 8.4 Métadonnées

Exemple :

``` json
{
  "document_type": "datasheet",
  "manufacturer": "Texas Instruments",
  "component": "TPS62130",
  "document_revision": "C",
  "source_url": "https://example.invalid/datasheet.pdf",
  "page": 12,
  "topic": "layout_recommendations",
  "language": "en",
  "source_authority": "manufacturer"
}
```

L'URL ci-dessus est illustrative et ne constitue pas une source réelle.

### 8.5 Recherche

Prévoir : - recherche vectorielle ; - recherche lexicale BM25 ; -
filtres par fabricant, référence, type de document et sujet ; -
reranking ; - citations avec document, révision, page et URL ; - seuil
de pertinence et réponse « information non trouvée ».

Pour les références exactes de composants, broches et valeurs,
privilégier aussi les requêtes SQL ou les outils déterministes.

### 8.6 Base technique structurée

Tables ou entités recommandées : - `manufacturers` - `components` -
`component_variants` - `pins` - `electrical_limits` -
`recommended_operating_conditions` - `packages` -
`symbol_footprint_mappings` - `application_circuits` -
`source_documents`

Chaque donnée technique doit conserver sa source, sa révision, son unité
et ses conditions d'application.

### 8.7 Knowledge Graph du projet

À construire à partir des données réelles du projet : - composants ; -
broches ; - nets ; - domaines d'alimentation ; - blocs fonctionnels ; -
relations de dépendance ; - contraintes.

Exemple de relation :

``` text
Net +3V3
  ├── alimente → U1.VDD
  ├── alimente → U2.VCC
  └── alimente → J3.Pin1
```

Ce graphe peut être construit dans une base relationnelle au départ. Une
base graphe dédiée n'est pas nécessaire pour le MVP.

### 8.8 Ce qui ne doit pas être dans le RAG

-   L'état courant du projet KiCad, qui doit être lu directement.
-   Les résultats ERC/DRC courants, qui doivent être recalculés.
-   Les prix et stocks, qui doivent provenir de sources dynamiques.
-   Les valeurs électriques critiques sans source, unité et conditions.
-   Les informations personnelles ou secrets intégrés aux fichiers.

------------------------------------------------------------------------

## 9. Sécurité, fiabilité et contrôle des modifications

### Niveaux de risque

  -----------------------------------------------------------------------
  Niveau                  Exemples                Politique
  ----------------------- ----------------------- -----------------------
  Lecture                 Lire composants, nets,  Autorisé
                          empreintes              

  Faible                  Modifier un champ       Selon politique
                          descriptif              utilisateur

  Moyen                   Déplacer un composant,  Plan + approbation
                          ajouter un label        configurable

  Élevé                   Modifier connexions,    Approbation explicite
                          supprimer des objets,   
                          router                  

  Critique                Export de fabrication,  Approbation explicite
                          modifications massives  renforcée
  -----------------------------------------------------------------------

### Contrôles obligatoires

-   Validation Pydantic des arguments.
-   Vérification que les UUID appartiennent au projet actif.
-   Vérification des préconditions et des contraintes.
-   Protection contre les chemins de fichiers non autorisés.
-   Interdiction d'exécuter du code arbitraire généré par le LLM.
-   Snapshot avant les opérations d'écriture.
-   Journal append-only des opérations.
-   Contrôle de version/fraîcheur du projet avant écriture.
-   Vérification après exécution.
-   Rollback si l'état final est incohérent.
-   Confirmation explicite avant export de fabrication.

### Contrat de résultat d'un outil

``` json
{
  "success": true,
  "operation": "move_footprint",
  "project_id": "project-123",
  "object_uuid": "uuid-example",
  "changes": {
    "old_position": [42.0, 30.0],
    "new_position": [45.0, 32.0]
  },
  "warnings": [],
  "message": "Empreinte déplacée."
}
```

Les identifiants et coordonnées sont des exemples.

### Transaction

Pour chaque séquence d'écriture : 1. vérifier que le projet est dans
l'état attendu ; 2. créer un snapshot ; 3. appliquer les opérations ; 4.
sauvegarder ; 5. relire les objets modifiés ; 6. lancer les contrôles
pertinents ; 7. enregistrer le résultat ; 8. restaurer le snapshot si la
politique de validation l'exige.

------------------------------------------------------------------------

## 10. Interface utilisateur

L'interface doit rendre visible ce que l'agent comprend et ce qu'il
s'apprête à faire.

### Écrans du MVP

1.  **Accueil / projets** : ouvrir ou sélectionner un projet KiCad.
2.  **Chat** : instructions en langage naturel et historique.
3.  **Contexte projet** : composants, nets, hiérarchie et résumé.
4.  **Plan d'action** : opérations proposées, arguments et risques.
5.  **Approbation** : accepter, refuser ou demander une modification.
6.  **Résultats** : opérations réalisées, ERC/DRC et avertissements.
7.  **Journal** : historique et restauration.

### Prévisualisation

Au départ, afficher un plan textuel et les objets concernés. Ajouter
ensuite une visualisation schématique et PCB avec comparaison
avant/après. Ne pas promettre une prévisualisation graphique fidèle
avant d'avoir validé la méthode de rendu et de synchronisation avec
KiCad.

------------------------------------------------------------------------

## 11. Feuille de route par phases

Les durées sont indicatives pour une personne expérimentée, hors aléas
liés à la couverture de l'IPC API.

### Phase 0 --- Faisabilité technique

**Durée indicative : 3 à 5 jours**

Livrables : - environnement KiCad 11 reproductible ; - connexion IPC API
; - prototype Python de lecture du schéma et du PCB ; - exécution de
`kicad-cli` ; - vérification des capacités disponibles ; - premier test
d'intégration Copilot SDK.

Critère de sortie : lire un projet d'exemple et produire un inventaire
structuré sans modifier les fichiers.

### Phase 1 --- Socle applicatif

**Durée indicative : 1 semaine**

Livrables : - dépôt et environnement de développement ; - FastAPI ; -
interface minimale ; - adaptateur `KiCadAdapter` ; - modèles Pydantic
; - logs structurés ; - base SQLite ; - tests unitaires.

Critère de sortie : l'application ouvre un projet et expose son état via
une API interne.

### Phase 2 --- Agent en lecture seule

**Durée indicative : 1 à 2 semaines**

Livrables : - intégration LangGraph ; - interface `LLMProvider` et
adaptateur Copilot ; - outils de lecture ; - contexte projet structuré
; - conversation avec historique ; - questions sur composants, broches
et nets.

Critère de sortie : répondre correctement à un jeu de questions de
référence, avec les données du projet à l'appui.

### Phase 3 --- RAG initial

**Durée indicative : 1 à 2 semaines**

Livrables : - ingestion de documentation KiCad ; - ingestion d'un petit
corpus de datasheets ; - ingestion de guides d'alimentation et PCB ; -
Qdrant ; - recherche hybride ; - métadonnées et citations ; - jeu de
tests de retrieval.

Critère de sortie : retrouver les passages pertinents et citer la source
et la page ; s'abstenir lorsque la source ne permet pas de répondre.

### Phase 4 --- Modifications schématiques

**Durée indicative : 2 à 3 semaines**

Livrables : - primitives d'ajout et modification ; - plan d'action
structuré ; - mode `dry_run` ; - approbation humaine LangGraph ; -
snapshots et rollback ; - contrôles ERC ; - journal des modifications.

Critère de sortie : réaliser des modifications simples sur des projets
de test, sans corruption et avec possibilité de retour arrière.

### Phase 5 --- Modifications PCB

**Durée indicative : 2 à 4 semaines**

Livrables : - lecture approfondie des empreintes et nets ; - déplacement
et rotation ; - opérations de pistes et zones lorsque l'API le permet
; - règles de validation géométrique ; - DRC ; - comparaison
avant/après.

Critère de sortie : effectuer des modifications PCB limitées et vérifier
le résultat.

### Phase 6 --- Conception assistée et circuits réutilisables

**Durée indicative : évolutive**

Livrables : - circuits de référence ; - outils métier composés ; - base
de composants structurée ; - règles de conception personnalisées ; -
recommandations de placement ; - assistance au routage ; - analyse des
contraintes électriques.

Critère de sortie : l'agent peut proposer une solution documentée,
traçable et vérifiable, sans présenter les recommandations du LLM comme
une certification de conception.

------------------------------------------------------------------------

## 12. Tests et critères d'acceptation

Créer un corpus de petits projets KiCad dédiés aux tests : - schéma
simple avec alimentation ; - microcontrôleur et bus I2C ; - connecteurs
et labels ; - PCB deux couches ; - zones de cuivre ; - pistes et vias
; - projet avec erreurs ERC ; - projet avec erreurs DRC ; - projet
hiérarchique.

### Tests à automatiser

  Domaine         Vérification
  --------------- ---------------------------------------------------
  Lecture         Composants, broches et nets extraits correctement
  IPC             Déconnexion/reconnexion et erreurs gérées
  Outils          Arguments invalides rejetés
  LLM             Outils appropriés sélectionnés
  Planification   Pas d'écriture avant approbation requise
  Exécution       Résultat conforme au plan
  Rollback        Restauration effective
  ERC/DRC         Résultats capturés et présentés
  RAG             Sources pertinentes et citations exactes
  Sécurité        Pas d'exécution de code arbitraire

### Mesures de qualité

-   taux de réussite des questions sur le projet ;
-   précision des outils sélectionnés ;
-   taux de plans valides ;
-   taux de réussite des opérations ;
-   nombre de régressions ERC/DRC ;
-   qualité des résultats RAG ;
-   latence moyenne ;
-   fréquence des demandes de clarification ;
-   taux de rollback.

Constituer un jeu de tests de référence et le rejouer à chaque évolution
du prompt, du modèle ou des outils.

------------------------------------------------------------------------

## 13. Priorisation : ce qu'il faut faire et ne pas faire

### À faire immédiatement

1.  Vérifier l'IPC API de KiCad 11 sur les cas d'usage prioritaires.
2.  Construire l'adaptateur KiCad et le modèle `ProjectContext`.
3.  Développer les outils de lecture.
4.  Construire le graphe LangGraph en lecture seule.
5.  Valider le mode d'intégration Copilot SDK.
6.  Ajouter les tests sur projets réels de démonstration.

### À faire ensuite

1.  RAG documentaire limité et de qualité.
2.  Approbation humaine.
3.  Snapshots et rollback.
4.  Modifications schématiques.
5.  ERC automatique.
6.  Modifications PCB et DRC.

### À éviter au début

-   Un système multi-agents complexe.
-   Un RAG massif et non contrôlé.
-   Un routeur PCB développé de zéro.
-   Laisser le LLM générer directement du code Python exécuté.
-   Laisser le LLM écrire directement dans les fichiers KiCad.
-   Exposer tous les outils à chaque appel.
-   Faire confiance à une réponse documentaire sans source.
-   Lancer des modifications massives sans transaction ni validation.

------------------------------------------------------------------------

## 14. Premier sprint : tâches concrètes

Le premier sprint doit démontrer la faisabilité de bout en bout, sans
modifier le projet.

    Ordre Tâche                                 Livrable
  ------- ------------------------------------- ------------------------------------
        1 Installer et documenter KiCad 11      Environnement reproductible
        2 Tester l'IPC API                      Script de connexion
        3 Tester la lecture schéma              Inventaire symboles/broches/nets
        4 Tester la lecture PCB                 Inventaire empreintes/couches/nets
        5 Tester `kicad-cli`                    Résultats ERC/DRC exportés
        6 Définir `KiCadAdapter`                Interface Python
        7 Définir `ProjectContext`              Modèle Pydantic
        8 Définir 8 à 10 outils de lecture      Catalogue initial
        9 Intégrer Copilot SDK                  Test de conversation
       10 Créer le graphe LangGraph             Agent en lecture seule
       11 Ajouter quelques tests de référence   Rapport de validation

### Démonstration attendue

Ouvrir un projet KiCad et poser les questions suivantes :

-   Combien de composants contient le schéma ?
-   Quels sont les composants connectés au net `+3V3` ?
-   Quelles broches de `U1` ne sont pas connectées ?
-   Quels nets ne sont pas routés sur le PCB ?
-   Existe-t-il des erreurs ERC ou DRC ?

L'agent doit répondre à partir des données extraites du projet, et non
de suppositions du modèle.

------------------------------------------------------------------------

## 15. Décisions à figer avant le développement complet

  -----------------------------------------------------------------------
  Sujet                               Décision recommandée
  ----------------------------------- -----------------------------------
  Orchestration                       LangGraph maître du workflow

  LLM                                 Copilot SDK encapsulé, après test
                                      de compatibilité

  Intégration KiCad                   IPC API via adaptateur dédié

  Première cible                      Lecture seule schéma + PCB

  Interface                           React + Tauri si application
                                      desktop moderne souhaitée

  RAG                                 Qdrant, recherche hybride

  Données composants                  SQL + sources documentaires

  Contexte projet                     Modèle structuré reconstruit depuis
                                      KiCad

  Écriture                            Outils métier validés, jamais de
                                      génération libre de fichiers

  Sécurité                            Approbation, snapshots, journal et
                                      rollback

  Multi-agent                         Nœuds spécialisés dans un graphe
                                      unique au départ
  -----------------------------------------------------------------------

------------------------------------------------------------------------

## 16. Références techniques à consulter

Vérifier systématiquement la documentation correspondant à la version
installée de KiCad et aux versions des SDK utilisées.

-   [KiCad --- documentation officielle](https://docs.kicad.org/)
-   [KiCad --- IPC
    API](https://dev-docs.kicad.org/en/apis-and-binding/ipc-api/)
-   [kicad-python --- paquet
    Python](https://pypi.org/project/kicad-python/)
-   [KiCad --- CLI](https://docs.kicad.org/11.0/en/cli/cli.html)
-   [LangGraph ---
    documentation](https://docs.langchain.com/oss/python/langgraph/overview)
-   [Qdrant --- documentation](https://qdrant.tech/documentation/)
-   [FastAPI --- documentation](https://fastapi.tiangolo.com/)
-   [Pydantic --- documentation](https://docs.pydantic.dev/)
-   [GitHub Copilot SDK --- dépôt et
    documentation](https://github.com/github/copilot-sdk)

------------------------------------------------------------------------

## Conclusion

La meilleure stratégie est de construire d'abord un **assistant qui
comprend parfaitement un projet KiCad**, avant de lui donner le droit de
le modifier.

Le socle doit reposer sur quatre éléments :

1.  Un adaptateur KiCad 11 fiable, fondé sur les interfaces officielles
    disponibles.
2.  Un modèle de données structuré représentant le projet.
3.  Un graphe LangGraph qui sépare analyse, planification, approbation,
    exécution et vérification.
4.  Une base de connaissances combinant RAG documentaire, données
    composants structurées et relations du projet.

Le premier jalon concret est un agent en lecture seule capable de
répondre à des questions précises sur un projet réel. Une fois ce jalon
fiable, l'ajout de capacités d'édition devient beaucoup plus
maîtrisable.
