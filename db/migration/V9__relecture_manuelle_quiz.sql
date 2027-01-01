-- Relecture manuelle des questions Code qui n'ont pas pu être corrigées (#116).
-- TRUE (défaut, comportement des quiz existants) : une tentative dont un harnais n'a pas pu
-- tourner est gardée « à revoir » pour l'enseignant. FALSE (quiz formatif, sans relecture) :
-- la question vaut 0 et la tentative est notée tout de suite.
ALTER TABLE Quiz ADD COLUMN manual_review BOOLEAN NOT NULL DEFAULT TRUE;
