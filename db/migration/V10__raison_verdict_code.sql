-- #116 — Raison d'un cas de test de code en échec, montrée à l'étudiant.
--
-- reason : code fixe (failed, compile_error, crash, time_limit, budget, not_graded, tampering,
-- environment, refused, teacher, no_code), jamais le diagnostic brut, qui peut citer le harnais
-- (les tests sont cachés). NULL pour un cas réussi et pour les verdicts antérieurs à cette version.
-- reason_detail : seulement l'erreur de compilation du code soumis compilé SEUL, ou le motif
-- d'un refus du code soumis ; NULL sinon.
ALTER TABLE Submission_Test_Case ADD COLUMN reason VARCHAR(32);
ALTER TABLE Submission_Test_Case ADD COLUMN reason_detail VARCHAR(2000);
