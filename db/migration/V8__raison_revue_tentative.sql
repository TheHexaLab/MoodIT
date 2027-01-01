-- #116 — Raison pour laquelle une tentative attend l'enseignant.
--
-- Un 0 n'est mis que si le harnais a tourné et rendu faux (ou si le code soumis ne compile pas
-- seul). Toute autre issue sans exécution du harnais (code soumis qui compile mais pas contre
-- l'API de l'énoncé, harnais de l'enseignant qui ne compile pas…) garde la tentative « à revoir »
-- ('review') : l'enseignant y lit ce diagnostic, puis relance la correction ou note à la main.
-- NULL pour une tentative gardée au plafond d'échecs sans verdict (le compte suffit à l'expliquer).
ALTER TABLE Attempt ADD COLUMN review_reason VARCHAR(2000);
