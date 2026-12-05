# AutoRental

Application Web de location de véhicules en libre-service.

## Technologies

- Backend : Django
- Frontend : React
- Base de données : MySQL
- API : REST
- Authentification : JWT
- Cloud : Microsoft Azure

## Structure du projet

- Documents_Reference : documents officiels du TFE
- Working_Documents : documents de travail
- Backend : code Django
- Frontend : code React
- Database : scripts SQL
- Azure : déploiement
- Docs_Developpement : documentation technique

## Documentation API

Le contrat OpenAPI est versionn? dans [Backend/schema.yml](Backend/schema.yml). Django expose le sch?ma via `/api/schema/` et l?interface Swagger via `/api/docs/`.

Pour r?g?n?rer le fichier depuis `Backend`, avec l?environnement virtuel actif :

```powershell
python manage.py spectacular --file schema.yml --validate --fail-on-warn
```

## Int?grit? des ?critures sur MySQL

MySQL ne cr?e pas les deux contraintes uniques conditionnelles suivantes.

| Contrainte Django | R?gle | Protection dans les services |
| --- | --- | --- |
| `interv_one_open_work_period` | Une seule p?riode ouverte (`ended_at IS NULL`) par intervention. | Les transitions qui ouvrent ou ferment une p?riode verrouillent la ligne `Intervention` avec `select_for_update()` dans une transaction. |
| `add_charge_one_provisional_per_type` | Un seul frais en statut `PROVISOIRE` par r?servation et par type. | L?enregistrement des frais et le r?glement de la caution verrouillent la m?me ligne `Reservation` dans une transaction. Le s?rialiseur rejette les types r?p?t?s dans une requ?te. |

Ces verrous s?rialisent les ?critures qui passent par les services. Une ?criture directe ou un import doit respecter la m?me convention. La validation Django seule est une v?rification applicative qui peut ?tre contourn?e entre la lecture et l??criture concurrente.

Pour garantir l?unicit? dans MySQL, une migration future devra d?abord rechercher les doublons existants. Elle pourra ensuite indexer deux colonnes g?n?r?es et nullables. La premi?re contiendrait l?identifiant d?intervention uniquement pour les p?riodes ouvertes. La seconde contiendrait le type de frais uniquement pour les lignes provisoires, avec un index unique compos? incluant l?identifiant de r?servation. Les valeurs `NULL` permettent de conserver plusieurs lignes historiques.

## Configuration locale et d?ploiement

- Le service MySQL de `docker-compose.yml` publie le port h?te `3308`. Pour Django lanc? depuis l?h?te et connect? ? ce service, renseigner `DB_HOST=127.0.0.1` et `DB_PORT=3308` dans `Backend/.env`. Le port `3306` correspond au port interne ou ? un MySQL local qui ?coute directement sur ce port.
- Django lit `STRIPE_PUBLISHABLE_KEY` et le frontend Vite lit `VITE_STRIPE_PUBLISHABLE_KEY`. La variable historique `STRIPE_PUBLIC_KEY` de l?exemple racine n?est pas lue par ces deux applications.
- Le d?ploiement Static Web Apps publie `Frontend/dist`. Le fichier `staticwebapp.config.json` fournit le repli de navigation pour React. L?API Django et le stockage Azure Blob utilisent leurs propres r?glages de production.
- En production, la limitation des appels d?authentification exige un Redis partag? configur? via `AUTH_RATE_LIMIT_REDIS_URL`. Une configuration Redis absente ou inaccessible fait ?chouer ces requ?tes de mani?re contr?l?e.
