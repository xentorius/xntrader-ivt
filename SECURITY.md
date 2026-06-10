# Politique de sécurité

## Signaler une vulnérabilité

Si vous découvrez une faille de sécurité (fuite de clés, injection, contournement des
garde-fous de risque, accès non autorisé au dashboard…), **ne créez pas d'issue publique**.

Utilisez le signalement privé GitHub :
**[Security → Report a vulnerability](https://github.com/xentorius/xntrader-ivt/security/advisories/new)**

Décrivez le problème, les étapes de reproduction et l'impact estimé. Vous recevrez une
réponse aussi vite que possible, et un correctif sera publié avant toute divulgation.

## Rappels pour les utilisateurs

- Vos clés API ne vivent que dans `.env` (jamais commité — protégé par `.gitignore`
  et par la push protection GitHub).
- Si une clé a pu fuiter : **révoquez-la immédiatement** chez le fournisseur
  (Anthropic / Google / Ouinex) et régénérez-en une.
- Dashboard exposé sur Internet = toujours derrière HTTPS + authentification
  (voir Phase 6 de l'installation guidée).
