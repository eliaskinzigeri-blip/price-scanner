# price-scanner

Scanner de chutes de prix sur des boutiques de niche (Shopify / WooCommerce). Alertes sur Discord.

## Fonctionnement
- `scan.yml` tourne toutes les 2 heures sur GitHub Actions.
- **Étape 1 (`fetch`)** : 20 machines lisent chacune une partie des boutiques (Cloudflare limite par adresse IP, donc une lecture lente par machine).
- **Étape 2 (`process`)** : un job rassemble les catalogues, met à jour l'historique des prix (cache GitHub `state.json`) et envoie les alertes.
- Alerte **forte** : baisse ≥ 70 %, prix ≤ 100 €, bénéfice estimé ≥ 50 €. Alerte **à surveiller** : baisse ≥ 50 %, bénéfice ≥ 30 €.
- Chaque passage lit un quart des boutiques (`--rotate`), pour rester léger : chacune est visée environ 3 fois par jour.
- `country` dans `shops.json` fixe la devise affichée par la boutique (sinon elle dépend du pays de la machine).
- Il faut 7 jours d'historique par article avant la première alerte.

## Réglages
- `shops.json` : boutiques par niche (et ratio de revente de chaque niche).
- `settings.json` : seuils, devises, pauses.
- Secret GitHub `DISCORD_WEBHOOK` : adresse du webhook Discord (ne jamais la mettre dans le code). Le workflow « Test Discord » vérifie qu'il marche.

## Test local
`python3 scanner.py --fetch --shard 3/40 --out out && python3 scanner.py --process out --dry-run`
