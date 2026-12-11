# GetaCar — AutoRental

Application web de location de véhicules en libre-service, développée dans le cadre de mon travail de fin d'études en informatique.

GetaCar permet de gérer l'ensemble du processus de location, de la réservation du véhicule jusqu'à sa restitution, sans passage par une agence physique.

## Technologies

- **Backend :** Python, Django, Django REST Framework
- **Frontend :** React, TypeScript, Vite
- **Base de données :** MySQL
- **API :** REST
- **Authentification :** JWT
- **Paiements et cautions :** Stripe
- **Stockage des fichiers :** Azure Blob Storage
- **E-mails transactionnels :** Brevo (SMTP)
- **Cache :** Redis
- **Conteneurisation :** Docker
- **Gestion de versions :** Git et GitHub

## Fonctionnalités principales

- Création de compte et vérification de l'identité.
- Consultation du catalogue et réservation des véhicules.
- Paiement en ligne et préautorisation de la caution.
- Simulation du déverrouillage du véhicule.
- États des lieux de départ et de retour avec photos.
- Gestion des frais supplémentaires et libération de la caution.
- Génération des factures PDF.
- Gestion du parc automobile et des interventions.
- Notifications internes et e-mails automatiques.
- Suppression de compte et anonymisation des données personnelles.
- Interface disponible en français, néerlandais et anglais.

## Rôles utilisateurs

- Visiteur
- Client
- Gestionnaire-comptable
- Administrateur
- Mécanicien
- Agent de nettoyage

## Structure du projet

- `Backend/` : API, modèles et logique métier Django.
- `Frontend/` : interfaces utilisateur React.
- `Database/` : scripts SQL.
- `Azure/` : configuration cloud et déploiement.
- `Documents_Reference/` : documents de référence du TFE.
- `Working_Documents/` : documents de travail.
- `Docs_Developpement/` : documentation technique.

## Sécurité et protection des données

- Contrôle des accès selon les rôles utilisateurs.
- Validation des données côté serveur.
- Gestion sécurisée des paiements par Stripe.
- Protection contre les réservations incompatibles.
- Soft Delete et anonymisation des comptes.
- Conservation de l'historique de location et de facturation.

## Tests et qualité du code

- Tests automatisés Django et React.
- Vérification TypeScript et ESLint.
- Analyse des dépendances et des vulnérabilités.
- Documentation de l'API avec OpenAPI.

## Environnement de démonstration

Le projet dispose d'une base de données de démonstration contenant 13 véhicules, des clients fictifs, des réservations et un historique d'interventions.

Les paiements sont réalisés en mode Stripe Test. Le déverrouillage des véhicules est simulé.

## Auteur

Nicolas Lierneux — Travail de fin d'études en informatique.
