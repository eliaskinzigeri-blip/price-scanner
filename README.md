# price-scanner

Scanner de chutes de prix sur des boutiques de niche (Shopify / WooCommerce). Alertes sur Discord.

## Fonctionnement
- `vm_scanner.py` tourne sur la VM (tâche Windows `Price-Scanner`, toutes les 2 heures, dossier `C:\\Scanner`).
- Chaque passage lit les boutiques les moins récemment lues, une requête toutes les 5 secondes, pendant 100 minutes au plus. Au bout de 3 refus (429) de suite, il s'arrête jusqu'au passage suivant.
- L'historique est dans `state.sqlite`, le webhook Discord dans `webhook.txt`, tous deux sur la VM seulement.
- `scan.yml` (GitHub Actions) reste en secours, à lancer à la main : la plupart des machines GitHub sont bloquées.
- Alerte **forte** : baisse ≥ 70 %, prix ≤ 100 €, bénéfice estimé ≥ 50 €. Alerte **à surveiller** : baisse ≥ 50 %, bénéfice ≥ 30 €.
- `country` dans `shops.json` fixe la devise affichée par la boutique (sinon elle dépend du pays de la machine).
- Il faut 7 jours d'historique par article avant la première alerte.

## Réglages
- `shops.json` : boutiques par niche (et ratio de revente de chaque niche).
- `settings.json` : seuils, devises, pauses.
- Secret GitHub `DISCORD_WEBHOOK` : adresse du webhook Discord (ne jamais la mettre dans le code). Le workflow « Test Discord » vérifie qu'il marche.

## Test local
`python3 scanner.py --fetch --shard 3/40 --out out && python3 scanner.py --process out --dry-run`
