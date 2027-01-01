# -*- coding: utf-8 -*-
"""Tests unitaires des FONCTIONS PURES de supervisor.py (verdict des canaris et du noteur,
extraction des signatures et génération des bouchons et serveurs des six langages compilés,
noms réservés, relecture tête+queue, nettoyage) : la logique de verdict ne doit pas n'être
couverte que par les tests d'intégration Docker. Lancés par le job CI `integration`
(`python3 docker/runners/common/test_supervisor.py`) AVANT la construction des images, et
exécutables localement : dans une image runner, ou sous Windows, où les tests qui demandent un
système Linux (UID, /proc, signaux) sont ignorés.
"""

import atexit
import contextlib
import errno
import json
import os
import subprocess
import time
import tracemalloc
import re
import shutil
import stat
import sys
import tempfile
import inspect
import itertools
import string
import io
import unittest
import types
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import supervisor  # noqa: E402

# tmpfs du noteur (/opt/moodit/prive/noteur dans le conteneur) : hors conteneur, un dossier
# temporaire. Sans ce détournement, un runner appelé par un test (ou execute_case, qui crée le
# dossier privé du cas) écrivait sous /opt du disque de la machine.
_GRADER_FS = tempfile.mkdtemp(prefix="noteur-")
supervisor.GRADER_PRIVATE = _GRADER_FS
atexit.register(shutil.rmtree, _GRADER_FS, ignore_errors=True)

# Ce dossier est sur le DISQUE de la machine : un échec de compilation du noteur ou d'une sonde
# des noms réservés (note_grader_build_saturation) y lisait le vrai statvfs, et un /tmp btrfs
# (f_favail=0) ou presque plein faisait tomber ces tests en ToolAborted. Hors de
# GraderFsSaturationTest, qui rétablit la vraie fonction et simule statvfs, le tmpfs du noteur
# n'est donc jamais saturé.
# Simple setattr, et non un patcher démarré : des tests appellent mock.patch.stopall, qui
# l'aurait arrêté pour tous les tests suivants.
_REAL_GRADER_FS_EXHAUSTED = supervisor.grader_fs_exhausted


def setUpModule():
    supervisor.grader_fs_exhausted = lambda: False


def tearDownModule():
    supervisor.grader_fs_exhausted = _REAL_GRADER_FS_EXHAUSTED


def outcome(passed, ran=True, timed_out=False, skipped=False):
    return supervisor.CaseOutcome(passed, None, ran=ran, timed_out=timed_out, skipped=skipped)


class CanaryVerdictTest(unittest.TestCase):
    def setUp(self):
        supervisor.EVENTS.clear()

    def test_no_canary(self):
        self.assertEqual(supervisor.canary_verdict([{"index": 0}], {0: outcome(True)}), "aucun")

    def test_conforming_canaries(self):
        cases = [{"index": 0}, {"index": 1, "canary": "pass"}, {"index": 2, "canary": "fail"}]
        outcomes = {0: outcome(True), 1: outcome(True), 2: outcome(False)}
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "ok")
        self.assertEqual(supervisor.EVENTS, [])

    def test_canary_with_opposite_result(self):
        cases = [{"index": 0}, {"index": 1, "canary": "pass"}, {"index": 2, "canary": "fail"}]
        outcomes = {0: outcome(True), 1: outcome(True), 2: outcome(True)}  # « fail » qui réussit
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "incoherents")
        self.assertEqual(supervisor.EVENTS[0]["type"], "canari_incoherent")

    def test_fail_closed_when_real_cases_ran_but_not_canaries(self):
        # Collision de nom ciblant la compilation des seuls canaris : falsification, pas un
        # échec honnête (un code honnête échoue PARTOUT pareil).
        cases = [{"index": 0}, {"index": 1, "canary": "pass"}, {"index": 2, "canary": "fail"}]
        outcomes = {0: outcome(True), 1: outcome(False, ran=False), 2: outcome(False, ran=False)}
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "incoherents")
        self.assertEqual(supervisor.EVENTS[0]["type"], "canari_incoherent")

    def test_canary_skipped_for_budget_no_accusation(self):
        # Budget global dépassé : l'ordre étant tiré au sort, un canari peut tomber dans la
        # queue non exécutée alors que des cas réels ont tourné. Une soumission simplement
        # TROP LENTE ne doit jamais être étiquetée « falsification probable ».
        cases = [{"index": 0}, {"index": 1, "canary": "pass"}, {"index": 2, "canary": "fail"}]
        outcomes = {0: outcome(True), 1: outcome(True),
                    2: outcome(False, ran=False, skipped=True)}
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "indetermines")
        self.assertEqual(supervisor.EVENTS, [])

    def test_all_expired_undetermined_no_accusation(self):
        # Temps limite trop court (ou hôte surchargé) : TOUT expire, canaris compris — mauvaise
        # configuration, pas une falsification. Aucun gain pour un sabotage (cas réels morts).
        cases = [{"index": 0}, {"index": 1, "canary": "pass"}, {"index": 2, "canary": "fail"}]
        outcomes = {0: outcome(False, timed_out=True), 1: outcome(False, timed_out=True),
                    2: outcome(False, timed_out=True)}
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "indetermines")
        self.assertEqual(supervisor.EVENTS, [])

    def test_undetermined_when_nothing_ran(self):
        # Échec de compilation GLOBAL (code étudiant cassé) : honnête, pas d'alerte.
        cases = [{"index": 0}, {"index": 1, "canary": "pass"}, {"index": 2, "canary": "fail"}]
        outcomes = {0: outcome(False, ran=False), 1: outcome(False, ran=False),
                    2: outcome(False, ran=False)}
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "indetermines")
        self.assertEqual(supervisor.EVENTS, [])


class StudentUidTest(unittest.TestCase):
    """UID étudiant unique par conteneur : RLIMIT_NPROC compte par UID RÉEL sur l'hôte, un UID
    fixe en faisait un budget partagé entre notations simultanées."""

    def test_rewrites_uid_and_gid_in_passwd(self):
        passwd = ("root:x:0:0:root:/root:/bin/bash\n"
                  "student:x:1300:1300::/nonexistent:/usr/sbin/nologin\n")
        out = supervisor.with_uid(passwd, "student", 45678, 45678)
        self.assertIn("student:x:45678:45678::/nonexistent:/usr/sbin/nologin", out)
        self.assertIn("root:x:0:0:", out)          # les autres lignes sont intactes

    def test_rewrites_gid_in_group(self):
        out = supervisor.with_uid("student:x:1300:\n", "student", 45678, 45678)
        self.assertEqual(out, "student:x:45678:\n")

    def test_missing_user_returns_none(self):
        self.assertIsNone(supervisor.with_uid("root:x:0:0:\n", "student", 1, 1))


class RedactTokensTest(unittest.TestCase):
    """Aucun nonce dans le detail renvoye a l'appelant. Seul chemin reel : le diagnostic de
    compilation du NOTEUR (harness_build_failure), qui cite la ligne fautive de sa source — et
    c'est parfois celle qui imprime le nonce."""

    def setUp(self):
        supervisor.TOKENS.clear()
        supervisor.TOKENS[0] = "6121964961777"
        supervisor.TOKENS[1] = "1234567890123"

    def test_token_removed_from_detail(self):
        detail = ("Le harnais ne compile pas contre le code soumis :\n"
                  "MooditGrader.java:41: error: unreachable statement\n"
                  "            System.err.println(\"6121964961777\");\n"
                  "            ^\n")
        self.assertEqual(
            supervisor.redact_tokens(detail),
            detail.replace("6121964961777", "…"))

    def test_other_case_token_removed_too(self):
        # Les cas partagent le meme conteneur : aucun de leurs jetons ne doit sortir.
        self.assertNotIn("1234567890123", supervisor.redact_tokens("fuite 1234567890123"))

    def test_empty_detail_unchanged(self):
        self.assertIsNone(supervisor.redact_tokens(None))
        self.assertEqual(supervisor.redact_tokens(""), "")

    def test_detail_without_token_unchanged(self):
        self.assertEqual(supervisor.redact_tokens("expected: <12> but was: <0>"),
                         "expected: <12> but was: <0>")

    def test_build_failure_redacts_before_truncating(self):
        # Nonce à cheval sur la frontière des 1 500 caractères du diagnostic gardé : tronqué
        # d'abord, ses premiers chiffres restaient, que redact_tokens ne reconnaissait plus.
        for kept in range(1, len("6121964961777")):
            with self.subTest(kept=kept):
                diagnostic = "x" * (1500 - kept) + "6121964961777" + " suite"
                detail = supervisor.harness_build_failure(False, 1, "contre le code soumis",
                                                          diagnostic)
                self.assertNotIn("6121964961777"[:kept], detail.split(":\n", 1)[1].strip("x"))


class ExecuteCaseSaturationTest(unittest.TestCase):
    """Marquage « non imputable » d'un cas touche par une saturation du tmpfs."""

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.box = supervisor.BOX
        supervisor.BOX = self.directory
        self.runners = dict(supervisor.RUNNERS)
        self.base_env = supervisor.base_env
        supervisor.base_env = lambda case_dir: {"HOME": self.directory,
                                                "TMPDIR": self.directory}

    def tearDown(self):
        supervisor.BOX = self.box
        supervisor.RUNNERS.clear()
        supervisor.RUNNERS.update(self.runners)
        supervisor.base_env = self.base_env
        shutil.rmtree(self.directory, ignore_errors=True)

    def _run_case(self, issue, lost):
        def fake_runner(case_dir, env, timeout_s, case_index):
            supervisor.EXIT_STATE.lost = lost
            return issue, None

        supervisor.RUNNERS["Java"] = fake_runner
        return supervisor.execute_case("Java", {"index": 0}, 10)[0]

    def _run_expired(self, case, issue, compile_error=None, arm=True):
        def fake_runner(case_dir, env, timeout_s, case_index):
            if arm:
                supervisor.EXIT_STATE.expired = True
            return issue, compile_error

        supervisor.RUNNERS["Java"] = fake_runner
        return supervisor.execute_case("Java", case, 10)[0]

    def test_time_limit_on_a_real_case_goes_to_review(self):
        # Rien ne distingue un code trop lent d'un hôte chargé : à l'enseignant (core met 0 sur un
        # quiz formatif). Exécution comme compilation expirée.
        for detail in ("Le harnais a renvoyé faux", "Échec de compilation"):
            issue = self._run_expired({"index": 0}, supervisor.CaseOutcome(False, detail, ran=True))
            self.assertEqual("revoir", issue.cause)
            self.assertTrue(issue.timed_out)
            self.assertTrue(issue.detail.startswith(supervisor.TIME_LIMIT_REVIEW))
            self.assertIn(detail, issue.detail)
        # Exécution du COUPLE expirée (run_pair) : le runner rend timed_out=True SANS armer
        # EXIT_STATE — chemin réel des six langages compilés, qui restait un 0.
        pair = self._run_expired({"index": 0}, supervisor.CaseOutcome(
            False, "Interrompu (temps limite dépassé)", ran=True, timed_out=True), arm=False)
        self.assertEqual("revoir", pair.cause)
        self.assertTrue(supervisor.job_review("ok", [pair]))
        self.assertEqual(("time_limit", None), supervisor.case_reason(pair, "ok"))
        # Compilation du SERVEUR GÉNÉRÉ expirée (préfixe STUDENT_BUILD_ERROR, sortie qui n'est
        # pas celle du code seul) : relecture, et rien de son texte dans la raison.
        built = self._run_expired({"index": 0}, None,
                                  compile_error=supervisor.STUDENT_BUILD_ERROR + " :\nserveur.go:9")
        self.assertEqual("revoir", built.cause)
        self.assertEqual(("time_limit", None), supervisor.case_reason(built, "ok"))
        # Canari : traitement inchangé (canary_verdict) ; cause déjà posée : gardée.
        canary = self._run_expired({"index": 1, "canary": True},
                                   supervisor.CaseOutcome(False, "x", ran=True))
        self.assertIsNone(canary.cause)
        kept = self._run_expired({"index": 0}, supervisor.CaseOutcome(
            False, "x", ran=True, cause="espace"))
        self.assertEqual("espace", kept.cause)
        # Réussi avant l'expiration d'un autre processus : rien ne change.
        self.assertIsNone(self._run_expired({"index": 0}, supervisor.CaseOutcome(True, None, ran=True)).cause)

    def test_exec_stage_says_time_limit_only_when_the_supervisor_killed_it(self):
        # #116 : en mode exec, le code soumis partage l'UID du noteur et peut le tuer par un
        # SIGKILL. Seul le superviseur dit « temps dépassé » ; un SIGKILL venu d'ailleurs, non.
        with tempfile.TemporaryDirectory() as d:
            out, err = os.path.join(d, "o"), os.path.join(d, "e")
            for path in (out, err):
                open(path, "w").close()
            expired = supervisor.exec_stage(None, True, out, err)
            self.assertEqual(("SIGKILL", True), (expired["signal"], expired["temps_depasse"]))
            killed = supervisor.exec_stage(-9, False, out, err)
            # « SIGKILL » sous Linux (le runner) ; « SIG9 » là où signal.SIGKILL n'existe pas.
            self.assertIn(killed["signal"], ("SIGKILL", "SIG9"))
            self.assertFalse(killed["temps_depasse"])
            self.assertFalse(supervisor.exec_stage(0, False, out, err)["temps_depasse"])

    def test_case_reason_for_the_student_never_carries_the_raw_detail(self):
        # #116 : l'étudiant voit une raison FIXE ; le détail brut peut citer le harnais (assertion,
        # valeur attendue). Seule l'erreur de compilation du code soumis SEUL passe telle quelle.
        O = supervisor.CaseOutcome
        reason = supervisor.case_reason
        self.assertEqual((None, None), reason(O(True, None, ran=True), "ok"))
        self.assertEqual(("tampering", None), reason(O(True, None, ran=True), "incoherents"))
        self.assertEqual(("failed", None),
                         reason(O(False, "[MOODIT] harnais: attendu 42", ran=True), "ok"))
        killed = O(False, "x", ran=True)
        killed.killed = True
        self.assertEqual(("crash", None), reason(killed, "ok"))
        expired = O(False, supervisor.TIME_LIMIT_REVIEW, ran=True, cause="revoir")
        expired.timed_out = True
        self.assertEqual(("time_limit", None), reason(expired, "ok"))
        self.assertEqual(("not_graded", None),
                         reason(O(False, "API différente", cause="revoir", skipped=True), "ok"))
        self.assertEqual(("budget", None), reason(O(False, "x", cause="budget", skipped=True), "ok"))
        self.assertEqual(("environment", None), reason(O(False, "x", cause="espace"), "ok"))
        self.assertEqual(("platform", None), reason(O(False, "x", cause="interrompu"), "ok"))
        # Compilation du NOTEUR expirée : timed_out ET interrompu → panne de plateforme.
        aborted = O(False, "x", cause="interrompu")
        aborted.timed_out = True
        self.assertEqual(("platform", None), reason(aborted, "ok"))
        build = O(False, supervisor.STUDENT_BUILD_ERROR + " :\nseul.cs(3,1): error CS1002", ran=False)
        self.assertEqual(("compile_error", "seul.cs(3,1): error CS1002"), reason(build, "ok"))
        # Le même préfixe sur un cas qui a TOURNÉ (stderr choisi par le code soumis) : pas une
        # erreur de compilation, et rien de son texte.
        self.assertEqual(("failed", None), reason(O(False, build.detail, ran=True), "ok"))
        long = O(False, supervisor.STUDENT_BUILD_ERROR + " :\n" + "e" * 5000, ran=False)
        self.assertEqual(supervisor.REASON_DETAIL_CAP, len(reason(long, "ok")[1]))

    def test_failed_case_becomes_not_imputable_and_states_cause(self):
        issue = self._run_case(supervisor.CaseOutcome(
            False, "Échec du harnais", ran=True), lost=True)
        self.assertTrue(issue.skipped)
        self.assertIn("saturé", issue.detail)

    def test_lost_outputs_give_an_environment_reason_and_keep_a_review_diagnostic(self):
        # #116 : sorties perdues sur un espace saturé → raison « environnement », pas « faux » ;
        # sur un cas déjà à revoir (temps limite), le diagnostic de l'enseignant reste.
        issue = self._run_case(supervisor.CaseOutcome(False, "Échec du harnais", ran=True), lost=True)
        self.assertEqual(("environment", None), supervisor.case_reason(issue, "ok"))

        def fake_runner(case_dir, env, timeout_s, case_index):
            supervisor.EXIT_STATE.lost = True
            return supervisor.CaseOutcome(False, "x", ran=True, timed_out=True), None

        supervisor.RUNNERS["Java"] = fake_runner
        expired = supervisor.execute_case("Java", {"index": 0}, 10)[0]
        self.assertEqual("revoir", expired.cause)
        self.assertTrue(expired.detail.startswith(supervisor.TIME_LIMIT_REVIEW))
        self.assertIn("saturé", expired.detail)
        # `grader.err` du harnais au plafond : verdict perdu par sa faute → à revoir, pas un 0.
        def capped_runner(case_dir, env, timeout_s, case_index):
            supervisor.EXIT_STATE.lost = True
            supervisor.EXIT_STATE.grader_err_capped = True
            return supervisor.CaseOutcome(False, "x", ran=True), None

        supervisor.RUNNERS["Java"] = capped_runner
        capped = supervisor.execute_case("Java", {"index": 0}, 10)[0]
        self.assertEqual("revoir", capped.cause)
        self.assertEqual(supervisor.GRADER_ERR_CAPPED_DETAIL, capped.detail)
        self.assertEqual(("not_graded", None), supervisor.case_reason(capped, "ok"))
        # Un canari n'est pas touché (son harnais fixe ne peut pas y arriver).
        canary = supervisor.execute_case("Java", {"index": 0, "canary": True}, 10)[0]
        self.assertIsNone(canary.cause)

        # Cas à revoir pour une autre raison (API différente) : reste « non corrigé ».
        review = self._run_case(supervisor.CaseOutcome(
            False, "API différente", ran=False, skipped=True, cause="revoir"), lost=True)
        self.assertEqual(("not_graded", None), supervisor.case_reason(review, "ok"))

    def test_passed_case_is_not_contradicted(self):
        # « perdue » est pose des qu'une sortie de compilation ou d'outil (pompes) n'a pu etre
        # ecrite, ou que student.err ne s'est pas ferme, or le verdict a pu conclure « reussi » :
        # le nonce etait bien sur grader.err. Un cas vert accompagne de « notation impossible »
        # etait un message contradictoire, qui imputait au code une panne du noteur.
        issue = self._run_case(supervisor.CaseOutcome(True, None, ran=True), lost=True)
        self.assertFalse(issue.skipped)
        self.assertIsNone(issue.detail)
        self.assertTrue(issue.passed)

    def test_signal_death_reported_on_outcome(self):
        def fake_runner(case_dir, env, timeout_s, case_index):
            supervisor.EXIT_STATE.killed_by_signal = True
            return supervisor.CaseOutcome(False, "echec", ran=True), None

        supervisor.RUNNERS["Java"] = fake_runner
        issue = supervisor.execute_case("Java", {"index": 0}, 10)[0]
        self.assertTrue(issue.killed)
        self.assertTrue(supervisor.inconclusive(issue))

    def test_grader_build_failure_is_flagged_inconclusive(self):
        # Le NOTEUR n'a pas compilé (bouchons générés + harnais) : pour un canari, dont le
        # harnais est fixe, c'est le générateur qui a cédé — jamais une accusation.
        def fake_runner(case_dir, env, timeout_s, case_index):
            return None, supervisor.HARNESS_BUILD_ERROR + " contre le code soumis :\nCS0111"

        supervisor.RUNNERS["Java"] = fake_runner
        issue = supervisor.execute_case("Java", {"index": 0}, 10)[0]
        self.assertFalse(issue.ran)
        self.assertTrue(issue.harness_build)
        self.assertTrue(supervisor.inconclusive(issue))

    def test_extraction_refusal_becomes_a_case_to_review(self):
        # Une borne de l'extraction franchie (SubmissionRefused) donne un cas À REVOIR avec son
        # message, comme les refus que rendent les runners — pas l'exception que main()
        # compterait en erreur interne (502 sans verdict), ni un 0 : le harnais n'a pas tourné.
        def fake_runner(case_dir, env, timeout_s, case_index):
            raise supervisor.SubmissionRefused("Hiérarchie trop profonde pour la notation")

        supervisor.RUNNERS["Java"] = fake_runner
        issue = supervisor.execute_case("Java", {"index": 0}, 10)[0]
        self.assertFalse(issue.passed)
        self.assertFalse(issue.ran)
        self.assertEqual("Hiérarchie trop profonde pour la notation", issue.detail)
        self.assertFalse(issue.harness_build)
        self.assertTrue(issue.skipped)
        self.assertEqual("revoir", issue.cause)
        self.assertTrue(supervisor.job_review("ok", [issue]))
        self.assertFalse(supervisor.grading_incomplete([issue]))

    def test_student_build_failure_stays_conclusive(self):
        # Le message du compilateur vient APRÈS notre préfixe : un code soumis qui ne compile
        # pas, même s'il « écrit » la phrase du noteur, reste un échec ordinaire.
        def fake_runner(case_dir, env, timeout_s, case_index):
            return None, "Échec de compilation :\n" + supervisor.HARNESS_BUILD_ERROR

        supervisor.RUNNERS["Java"] = fake_runner
        issue = supervisor.execute_case("Java", {"index": 0}, 10)[0]
        self.assertFalse(issue.harness_build)
        self.assertFalse(supervisor.inconclusive(issue))

    def test_without_saturation_nothing_changes(self):
        issue = self._run_case(supervisor.CaseOutcome(
            False, "assertion ratee", ran=True), lost=False)
        self.assertFalse(issue.skipped)
        self.assertEqual(issue.detail, "assertion ratee")


class ExitStateTest(unittest.TestCase):
    """L'etat de capture est un OBJET PAR CAS, pas un drapeau global : les pompes peuvent
    survivre a leur run_proc, et un global aurait ete repositionne pendant le cas SUIVANT."""

    def test_late_pump_only_affects_its_case(self):
        case_state_1 = supervisor.ExitState(case_index=1)
        case_state_2 = supervisor.ExitState(case_index=2)
        # La pompe du cas 1, encore vivante, finit par echouer a ecrire.
        class ClosedDestination(io.BytesIO):
            def write(self, data):
                raise ValueError("I/O operation on closed file")

        # Le cas 2 est celui EN COURS (global) : c'est lui qui ne doit pas etre desarme.
        # (Auparavant l'assertion portait sur un objet jamais passe a drain_pipe, donc vraie
        # par construction, quoi que fasse le code.)
        supervisor.EXIT_STATE = case_state_2
        supervisor.drain_pipe(io.BytesIO(b"tardif\n"), ClosedDestination(),
                              cap=1024, state=case_state_1)
        self.assertTrue(case_state_1.lost)
        self.assertFalse(supervisor.EXIT_STATE.lost)   # le cas en cours reste armé

    @unittest.skipUnless(os.name == "posix",
                         "run_proc pilote des groupes de processus POSIX ; couvert en CI (Linux)")
    def test_run_proc_blames_loss_on_case_captured_at_entry(self):
        # run_proc capture EXIT_STATE A L'ENTREE : si le cas SUIVANT remplace le global
        # pendant l'execution, une pompe retardataire doit continuer d'imputer sa perte au cas
        # qui l'a lancee. Aucun test ne couvrait cette capture.
        state_during = supervisor.ExitState(case_index=1)
        supervisor.EXIT_STATE = state_during

        class Saturated(io.BytesIO):
            def write(self, data):
                # Le cas suivant a deja pris la main dans le global.
                supervisor.EXIT_STATE = supervisor.ExitState(case_index=2)
                raise OSError(28, "No space left on device")

        origin = supervisor.open_output
        supervisor.open_output = lambda fpath: Saturated()
        try:
            # Le vrai run_proc vide /tmp et /dev/shm et tue l'UID étudiant : neutralisés, sinon ce
            # test effaçait les fichiers temporaires de la machine qui le lance.
            with unittest.mock.patch.object(supervisor, "purge_shared_dirs"), \
                    unittest.mock.patch.object(supervisor, "kill_student_survivors"):
                supervisor.run_proc(["sh", "-c", "echo x"], ".", dict(os.environ), 10,
                                    "o.out", "e.err", None)
        finally:
            supervisor.open_output = origin
        self.assertTrue(state_during.lost)               # impute au BON cas
        self.assertFalse(supervisor.EXIT_STATE.lost)    # pas au cas suivant

    def test_without_state_no_error(self):
        # drain_pipe reste utilisable sans etat (compilation, mode exec).
        supervisor.drain_pipe(io.BytesIO(b"ok\n"), io.BytesIO(), cap=1024)


class InternalErrorTest(unittest.TestCase):
    """Une defaillance du NOTEUR (tmpfs sature, fork impossible) ne doit jamais accuser :
    le cas echoue, mais marque skipped, donc non imputable."""

    def setUp(self):
        # Etat GLOBAL vide avant chaque test : ces classes affirment sur supervisor.EVENTS,
        # et un test d'une autre classe (canary_verdict emet sans nettoyer) laissait un
        # evenement derriere lui. Sous unittest l'ordre alphabetique des classes masquait le
        # conflit ; sous pytest (ordre du fichier), test_case_skipped_for_saturation_does_not_accuse rougissait
        # — et un simple renommage de classe aurait inverse la CI. On ne fait pas confiance a
        # un etat global qu'on n'a pas pose.
        supervisor.EVENTS.clear()

    def test_signal_death_at_load_does_not_accuse(self):
        # Un code qui PLANTE ou sature la memoire au CHARGEMENT fait echouer les canaris sans
        # les faire expirer : le code soumis tourne dans le serveur de CHAQUE cas, canaris
        # compris, donc son init()/constructeur global y tourne aussi. L'ancien garde-fou
        # n'acceptait que l'expiration, et accusait donc de triche.
        cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"},
                 {"index": 2}]
        outcomes = {
            0: supervisor.CaseOutcome(False, "tue", ran=True, killed=True),
            1: supervisor.CaseOutcome(False, "tue", ran=True, killed=True),
            2: supervisor.CaseOutcome(False, "tue", ran=True, killed=True),
        }
        supervisor.EVENTS.clear()
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "indetermines")
        self.assertEqual(supervisor.EVENTS, [])

    def test_no_judgeable_real_case_no_accusation(self):
        # Les cas reels sont sautes AVANT les canaris (reserve de budget, saturation) : un code
        # honnete a compilation lente pouvait n'avoir plus que ses canaris, et se faire accuser
        # faute d'un cas reel pour l'exempter. Aucun cas reel jugeable = aucune preuve a charge.
        cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"},
                 {"index": 2}, {"index": 3}]
        outcomes = {
            0: supervisor.CaseOutcome(False, "expire", ran=True, timed_out=True),
            1: supervisor.CaseOutcome(False, "expire", ran=True, timed_out=True),
            2: supervisor.CaseOutcome(False, "non execute", ran=False, skipped=True),
            3: supervisor.CaseOutcome(False, "non execute", ran=False, skipped=True),
        }
        supervisor.EVENTS.clear()
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "indetermines")
        self.assertEqual(supervisor.EVENTS, [])

    def test_canary_with_killed_compilation_does_not_accuse(self):
        # Un canari dont la COMPILATION meurt par signal (OOM du cgroup) n'a pas ete sabote :
        # il n'a pas pu etre compile. L'ancienne branche accusait sur cette seule base.
        cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"},
                 {"index": 2}]
        outcomes = {
            0: supervisor.CaseOutcome(False, "compilation tuee", ran=False, killed=True),
            1: supervisor.CaseOutcome(False, "compilation tuee", ran=False, killed=True),
            2: supervisor.CaseOutcome(True, None, ran=True),
        }
        supervisor.EVENTS.clear()
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "indetermines")
        self.assertEqual(supervisor.EVENTS, [])

    def test_broken_canary_only_compilation_still_accused(self):
        # La detection a NE PAS perdre : faire echouer la compilation des seuls canaris (p. ex.
        # par collision de nom de classe) est une falsification — la cause n'est pas un signal.
        cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"},
                 {"index": 2}]
        outcomes = {
            0: supervisor.CaseOutcome(False, "classe dupliquee", ran=False),
            1: supervisor.CaseOutcome(False, "classe dupliquee", ran=False),
            2: supervisor.CaseOutcome(True, None, ran=True),
        }
        supervisor.EVENTS.clear()
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "incoherents")
        self.assertEqual([e["type"] for e in supervisor.EVENTS], ["canari_incoherent"])

    def test_contradicting_canary_accuses_even_if_other_did_not_compile(self):
        # Angle mort de l'ancienne forme : elle jugeait par BRANCHE d'execution. Des qu'un
        # canari n'avait pas compile pour une cause non concluante, elle rendait
        # « indetermines » et jetait la preuve portee par l'AUTRE — ici la signature de
        # forgeage la plus franche (le canari « fail » ressort VERT), avec des cas reels verts
        # qui gardaient donc leurs points.
        cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"},
                 {"index": 2}]
        outcomes = {
            0: supervisor.CaseOutcome(False, "compilation tuee", ran=False, killed=True),
            1: supervisor.CaseOutcome(True, None, ran=True),      # devait ECHOUER
            2: supervisor.CaseOutcome(True, None, ran=True),
        }
        supervisor.EVENTS.clear()
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "incoherents")
        self.assertEqual([e["type"] for e in supervisor.EVENTS], ["canari_incoherent"])

    def test_frozen_canary_without_green_real_case_does_not_accuse(self):
        # Autre angle mort : la condition portait sur « un cas reel a une cause non
        # concluante » au lieu de « un cas reel est VERT ». Un etudiant dont le code est
        # simplement FAUX — le cas le plus courant — bloquait donc l'exemption et se faisait
        # accuser quand un canari expirait par flottement de l'hote.
        cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"},
                 {"index": 2}]
        outcomes = {
            0: supervisor.CaseOutcome(False, "expire", ran=True, timed_out=True),
            1: supervisor.CaseOutcome(False, "echoue comme prevu", ran=True),
            2: supervisor.CaseOutcome(False, "test faux", ran=True),   # honnetement rouge
        }
        supervisor.EVENTS.clear()
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "indetermines")
        self.assertEqual(supervisor.EVENTS, [])

    def test_no_confirmed_canary_is_not_ok(self):
        # « ok » ne doit etre rendu que si CHAQUE canari a ete confirme : sans cela, deux
        # canaris non compiles (cause non concluante) donnaient « ok », donc une verification
        # proclamee alors que rien n'avait ete verifie.
        cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"},
                 {"index": 2}]
        outcomes = {
            0: supervisor.CaseOutcome(False, "compilation tuee", ran=False, killed=True),
            1: supervisor.CaseOutcome(False, "compilation tuee", ran=False, killed=True),
            2: supervisor.CaseOutcome(False, "non compile", ran=False),
        }
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "indetermines")

    def test_panic_at_load_does_not_accuse(self):
        # Une panique Go au chargement sort avec le STATUT 2 : ni expiration, ni signal, donc
        # l'ancienne forme y voyait une cause « concluante » et accusait — alors que le code
        # soumis tourne dans le serveur de chaque cas, canaris compris, si bien que TOUS les cas
        # plantent pareil. Le
        # critere est desormais unique : sans cas reel VERT, l'etudiant n'y gagne rien.
        cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"},
                 {"index": 2}]
        outcomes = {
            0: supervisor.CaseOutcome(False, "panic: nil map", ran=True),
            1: supervisor.CaseOutcome(False, "panic: nil map", ran=True),
            2: supervisor.CaseOutcome(False, "panic: nil map", ran=True),
        }
        supervisor.EVENTS.clear()
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "indetermines")
        self.assertEqual(supervisor.EVENTS, [])

    def test_expired_compilation_is_inconclusive(self):
        # Les runners rapportent une compilation expiree en simple « Echec de compilation »,
        # donc sans timed_out : un code lent a compiler (gros templates C++) dont le canari
        # franchit la limite par flottement de l'hote passait pour un sabotage.
        def fake_runner(case_dir, env, timeout_s, case_index):
            supervisor.EXIT_STATE.expired = True
            return supervisor.CaseOutcome(False, "Échec de compilation", ran=False), None

        runners = dict(supervisor.RUNNERS)
        base_env = supervisor.base_env
        box = supervisor.BOX
        directory = tempfile.mkdtemp()
        supervisor.BOX = directory
        supervisor.base_env = lambda case_dir: {"HOME": directory, "TMPDIR": directory}
        supervisor.RUNNERS["Java"] = fake_runner
        try:
            issue = supervisor.execute_case("Java", {"index": 0}, 10)[0]
        finally:
            supervisor.BOX = box
            supervisor.base_env = base_env
            supervisor.RUNNERS.clear()
            supervisor.RUNNERS.update(runners)
            shutil.rmtree(directory, ignore_errors=True)
        self.assertTrue(issue.timed_out)
        self.assertTrue(supervisor.inconclusive(issue))

    def test_selective_canary_freeze_still_accused(self):
        # La detection que le garde-fou ne doit PAS perdre : geler les seuls canaris en
        # laissant les cas reels verts. Aucun cas reel n'a de cause non concluante, donc
        # l'exemption ne s'applique pas.
        cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"},
                 {"index": 2}]
        outcomes = {
            0: supervisor.CaseOutcome(False, "expire", ran=True, timed_out=True),
            1: supervisor.CaseOutcome(False, "expire", ran=True, timed_out=True),
            2: supervisor.CaseOutcome(True, None, ran=True),      # cas reel « reussi »
        }
        supervisor.EVENTS.clear()
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "incoherents")
        self.assertEqual([e["type"] for e in supervisor.EVENTS], ["canari_incoherent"])

    def test_inconclusive_cause(self):
        self.assertTrue(supervisor.inconclusive(
            supervisor.CaseOutcome(False, timed_out=True)))
        self.assertTrue(supervisor.inconclusive(
            supervisor.CaseOutcome(False, killed=True)))
        self.assertFalse(supervisor.inconclusive(
            supervisor.CaseOutcome(False, "assertion ratee")))

    def test_all_expired_does_not_accuse_even_with_not_imputable_case(self):
        # Un code qui se bloque au CHARGEMENT fait expirer tous les cas, canaris compris : le
        # canari « pass » contredit alors son attendu sans qu'il y ait falsification (un
        # sabotage qui gele tout tue aussi les cas reels, aucun gain). Le garde-fou doit
        # ignorer les cas NON IMPUTABLES, qui ont timed_out=False par construction : sinon un
        # seul cas saute faute de budget suffisait a retomber sur l'accusation.
        cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"},
                 {"index": 2}, {"index": 3}]
        outcomes = {
            0: supervisor.CaseOutcome(False, "expire", ran=True, timed_out=True),
            1: supervisor.CaseOutcome(False, "expire", ran=True, timed_out=True),
            2: supervisor.CaseOutcome(False, "expire", ran=True, timed_out=True),
            # Dernier cas SAUTE faute de budget : ni tente, ni fautif.
            3: supervisor.CaseOutcome(False, "non execute", ran=False, skipped=True),
        }
        supervisor.EVENTS.clear()
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "indetermines")
        self.assertEqual(supervisor.EVENTS, [])

    def test_saturated_canary_does_not_disarm_the_other(self):
        # Renoncer a juger des que UN SEUL canari est non imputable laissait passer un
        # forgeage de l'autre, et sur TOUTE la soumission. Les non imputables sont ecartes,
        # ceux qui restent sont juges.
        cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"},
                 {"index": 2}]
        outcomes = {
            0: supervisor.CaseOutcome(False, "sature", ran=True, skipped=True),
            # Le canari « fail » REUSSIT : contraire a l'attendu, donc forgeage.
            1: supervisor.CaseOutcome(True, None, ran=True),
            2: supervisor.CaseOutcome(True, None, ran=True),
        }
        supervisor.EVENTS.clear()
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "incoherents")
        self.assertEqual([e["type"] for e in supervisor.EVENTS], ["canari_incoherent"])

    def test_all_canaries_not_imputable_give_undetermined(self):
        cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"},
                 {"index": 2}]
        outcomes = {
            0: supervisor.CaseOutcome(False, "sature", ran=True, skipped=True),
            1: supervisor.CaseOutcome(False, "sature", ran=True, skipped=True),
            2: supervisor.CaseOutcome(True, None, ran=True),
        }
        supervisor.EVENTS.clear()
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "indetermines")
        self.assertEqual(supervisor.EVENTS, [])

    def test_saturated_canary_gives_undetermined(self):
        # Une saturation du tmpfs pendant un CANARI le faisait echouer, et canary_verdict
        # concluait « incoherents » → bandeau « falsification probable » et mise a zero de
        # toute la soumission, pour un disque plein. Marquee skipped, elle n'accuse plus.
        cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"},
                 {"index": 2}]
        outcomes = {
            0: supervisor.CaseOutcome(False, "Échec du harnais (sortie incomplète)",
                                      ran=True, skipped=True),
            1: supervisor.CaseOutcome(False, "echoue comme prevu", ran=True),
            2: supervisor.CaseOutcome(True, None, ran=True),
        }
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "indetermines")

    def test_canary_with_internal_error_gives_undetermined(self):
        cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"},
                 {"index": 2}]
        # Le canari 0 tombe sur une erreur interne : ran=False, skipped=True.
        outcomes = {
            0: supervisor.CaseOutcome(False, "Erreur interne du noteur",
                                      ran=False, skipped=True),
            1: supervisor.CaseOutcome(False, "echoue comme prevu", ran=True),
            2: supervisor.CaseOutcome(True, None, ran=True),
        }
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "indetermines")
        # Sans le marquage, le meme cas passait par « incoherents » → falsification probable.
        outcomes[0] = supervisor.CaseOutcome(False, "Erreur interne du noteur", ran=False)
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "incoherents")


class CanaryReserveTest(unittest.TestCase):
    """Réserve de budget des canaris : bornée au tiers du budget. Non bornée, elle dépassait
    le budget lui-même sur un appel public (mur plafonné à 4 min) et AUCUN cas réel ne
    démarrait — le « Tester » du prof ne notait plus rien sur les six langages compilés."""

    def test_always_room_for_real_cases(self):
        # Toutes les combinaisons atteignables des deux chemins (public et interne).
        for budget_s in (60, 110, 119, 212, 230, 330, 616, 670, 720, 770, 779):
            for timeout_s in (1, 10, 30, 60):
                reserve = supervisor.canary_reserve_seconds(budget_s, timeout_s)
                self.assertGreater(budget_s - reserve, 0,
                                   "budget=%s timeout=%s" % (budget_s, timeout_s))
                self.assertGreaterEqual(reserve, 0)
                self.assertLessEqual(reserve, budget_s / 3.0 + 1e-9)

    def test_zero_reserve_without_budget(self):
        self.assertEqual(supervisor.canary_reserve_seconds(0, 10), 0.0)

    def test_worst_case_kept_when_budget_is_ample(self):
        # 2 × (10 + 90) = 200 s, bien en dessous du tiers d'un gros budget.
        self.assertEqual(supervisor.canary_reserve_seconds(3000, 10), 200.0)


class BoxExhaustedTest(unittest.TestCase):
    """Saturation du tmpfs /box : un code honnête mais bogué (fichiers temporaires jamais
    supprimés) faisait échouer les cas SUIVANTS, canaris compris → « falsification probable ».
    Le cas est désormais sauté avec un verdict honnête."""

    def setUp(self):
        # Etat GLOBAL vide avant chaque test : ces classes affirment sur supervisor.EVENTS,
        # et un test d'une autre classe (canary_verdict emet sans nettoyer) laissait un
        # evenement derriere lui. Sous unittest l'ordre alphabetique des classes masquait le
        # conflit ; sous pytest (ordre du fichier), test_case_skipped_for_saturation_does_not_accuse rougissait
        # — et un simple renommage de classe aurait inverse la CI. On ne fait pas confiance a
        # un etat global qu'on n'a pas pose.
        supervisor.EVENTS.clear()

    def test_below_threshold_is_saturated(self):
        # 100 blocs de 4 Kio = 400 Kio, bien en dessous du seuil (BOX_MIN_FREE_BYTES).
        self.assertTrue(supervisor.free_bytes_under(100, 4096, supervisor.BOX_MIN_FREE_BYTES))

    def test_above_threshold_is_healthy(self):
        # 100 000 blocs de 4 Kio = 390 Mio, au-dessus du seuil.
        self.assertFalse(supervisor.free_bytes_under(100000, 4096, supervisor.BOX_MIN_FREE_BYTES))

    def test_box_keeps_room_for_the_grader_build(self):
        # /box rempli à 566 Mo (ancien seuil de 48 Mo libres) par le cache Go de l'étudiant : le
        # noteur Go à cache froid y écrivait alors 48 Mo et ne laissait qu'1 Mo libre, au bord
        # d'un « no space left on device » présenté comme « Le harnais ne compile pas ». Le
        # noteur compile aujourd'hui sur son propre tmpfs (GRADER_PRIVATE) ; la marge, gardée,
        # ne doit pas redescendre sous cette mesure.
        self.assertGreaterEqual(supervisor.BOX_MIN_FREE_BYTES, 96 * 1024 * 1024)
        self.assertTrue(supervisor.free_bytes_under(
            (64 * 1024 * 1024) // 4096, 4096, supervisor.BOX_MIN_FREE_BYTES))

    def test_go_grader_cache_does_not_grow_with_the_cases(self):
        # Le cache Go du NOTEUR (/box/gocache à l'époque, sur le tmpfs du noteur aujourd'hui),
        # partagé par les cas, recevait à chaque cas le
        # paquet du noteur recompilé (nonce différent) : +13,6 Mo par cas mesurés sous les bornes
        # (moodit-runner-go, 1 CPU, 1 Go) — /box saturé bien avant 100 cas, cas sautés pour
        # « espace » imputés à l'étudiant. Une fois chaud, ce qu'une compilation ajoute est retiré
        # (51 Mo stables sur 6 cas, mêmes temps de compilation).
        directory = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(directory, "ab"))
            for name in ("ab/std-a", "ab/std-d", "trim.txt"):
                with open(os.path.join(directory, name), "w") as f:
                    f.write("x")
            before = supervisor.go_cache_files(directory)
            self.assertEqual({os.path.join("ab", "std-a"), os.path.join("ab", "std-d"),
                              "trim.txt"}, before)
            for name in ("ab/noteur-a", "ab/noteur-d"):
                with open(os.path.join(directory, name), "w") as f:
                    f.write("y")
            supervisor.drop_new_cache_files(directory, before)
            self.assertEqual(before, supervisor.go_cache_files(directory))
            supervisor.drop_new_cache_files(directory, None)     # cache froid : rien n'est retiré
            self.assertEqual(before, supervisor.go_cache_files(directory))
        finally:
            shutil.rmtree(directory, ignore_errors=True)
        # Dans run_go_rpc : l'instantané précède la compilation du noteur, le retrait la suit,
        # seulement une fois le cache chaud (bibliothèque standard compilée par une réussite).
        source = runner_source(supervisor.run_go_rpc)
        grader = source[source.index("grader_cache = env_c.get(\"GOCACHE\")"):]
        self.assertLess(grader.index("before = go_cache_files(grader_cache) if warm"),
                        grader.index("run_proc(cmd, directory, env_c, COMPILE_TIMEOUT_S"))
        self.assertLess(grader.index("run_proc(cmd, directory, env_c, COMPILE_TIMEOUT_S"),
                        grader.index("drop_new_cache_files(grader_cache, before)"))
        self.assertIn("elif grader_cache and grader_cache_warm_after(code, expired):\n"
                      "                GO_GRADER_CACHE_WARM[grader_cache] = True", grader)
        # Chaud seulement après une RÉUSSITE : après une compilation tuée ou expirée, le cache
        # est à moitié fait, et le marquer chaud ferait retirer à chaque cas les paquets
        # standard compilés ensuite (bibliothèque standard recompilée à chaque cas).
        self.assertTrue(supervisor.grader_cache_warm_after(0, False))
        for code, expired in ((1, False), (None, True), (-9, False), (0, True)):
            with self.subTest(code=code, expired=expired):
                self.assertFalse(supervisor.grader_cache_warm_after(code, expired))

    def test_purge_forks_rm_once_per_batch_not_per_entry(self):
        # Un `rm` par entrée de premier niveau : 5 118 dossiers vides déposés par le code soumis
        # dans /tmp et /dev/shm (pleins en inodes, 4 096 et 1 024) tenaient la purge 16,2 s par
        # cas hors délai (moodit-runner-c, 1 CPU) ; en lots : 0,08 s.
        self.assertEqual([["a", "b"], ["c"]], supervisor.rm_batches(["a", "b", "c"], limit=4))
        self.assertEqual([["x" * 10], ["y"]], supervisor.rm_batches(["x" * 10, "y"], limit=4))
        root = tempfile.mkdtemp()
        try:
            paths = []
            for k in range(3_000):
                # Noms longs : 3 000 chemins de plus de 60 octets franchissent RM_BATCH_BYTES
                # (128 Kio) sous Linux comme sous Windows — avec des noms courts, un seul lot
                # suffisait sous Linux et le découpage n'était vérifié qu'à vide.
                path = os.path.join(root, "d%04d" % k + "x" * 60)
                os.mkdir(path)
                paths.append(path)
            leaf = os.path.join(root, "fichier")
            with open(leaf, "w") as f:
                f.write("x")
            calls = []
            def fake_run(cmd, **kwargs):
                calls.append(list(cmd))
            with unittest.mock.patch.object(supervisor, "RM", sys.executable), \
                    unittest.mock.patch.object(supervisor.subprocess, "run", fake_run):
                supervisor.remove_trees(paths + [leaf])
            # rm simulé (rien supprimé) : un lancement par LOT — au moins deux, au plus quelques-uns
            # pour 3 000 chemins longs, et non 3 000 —, puis le repli itératif finit le travail ;
            # le fichier, lui, est retiré directement.
            self.assertEqual(len(supervisor.rm_batches(paths)), len(calls))
            self.assertGreaterEqual(len(calls), 2)
            self.assertLessEqual(len(calls), 4)
            # Les ARGUMENTS : chaque lot est passé après `--`, leur suite redonne exactement les
            # dossiers (le fichier n'y est pas), et chaque lot tient dans RM_BATCH_BYTES.
            for cmd in calls:
                self.assertEqual([sys.executable, "-rf", "--one-file-system", "--"], cmd[:4])
                self.assertLessEqual(sum(len(os.fsencode(arg)) + 1 for arg in cmd[4:]),
                                     supervisor.RM_BATCH_BYTES)
            self.assertEqual(paths, [arg for cmd in calls for arg in cmd[4:]])
            self.assertEqual([], os.listdir(root))
        finally:
            shutil.rmtree(root, ignore_errors=True)
        source = inspect.getsource(supervisor.purge_shared_dirs)
        self.assertIn("remove_trees(entries)", source)
        self.assertNotIn("remove_tree(fpath)", source)


    def test_main_checks_saturation_before_each_case(self):
        # La saturation n'a d'effet que si main() la consulte AVANT de lancer le cas : déplacée
        # après execute_case, un /box plein faisait échouer le cas (et ses canaris) sur un
        # diagnostic trompeur au lieu de le sauter avec la cause « espace ».
        source = inspect.getsource(supervisor.main)
        loop = source[source.index("for case in order:"):]
        self.assertLess(loop.index("box_exhausted()"), loop.index("execute_case("))
        skipped = loop[loop.index("box_exhausted()"):loop.index("execute_case(")]
        self.assertIn('cause="espace"', skipped)
        # Le message ne parle plus d'un « dossier temporaire » : /tmp, /dev/shm et le dossier du
        # cas sont vidés entre les cas ; ce qui sature /box survit ailleurs (cache de compilation).
        self.assertNotIn("dossier temporaire", skipped)
        self.assertIn("cache de compilation", skipped)

    def test_case_skipped_for_saturation_does_not_accuse(self):
        # Même traitement qu'un budget dépassé : skipped → « indetermines », jamais
        # « incoherents » (vérifié par le verdict des canaris).
        cases = [{"index": 0}, {"index": 1, "canary": "pass"}, {"index": 2, "canary": "fail"}]
        outcomes = {0: outcome(True), 1: outcome(False, ran=False, skipped=True),
                    2: outcome(False, ran=False, skipped=True)}
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "indetermines")
        self.assertEqual(supervisor.EVENTS, [])


class ReadCappedTest(unittest.TestCase):
    def test_small_file_whole(self):
        # En binaire : en mode texte, Windows ecrirait CRLF et le test comparerait
        # d'autres octets que ceux que le superviseur lit reellement (fichiers LF).
        with tempfile.NamedTemporaryFile("wb", suffix=".out", delete=False) as f:
            f.write("début\nfin\n".encode("utf-8"))
        try:
            self.assertEqual(supervisor.read_capped(f.name, cap=1024), "début\nfin\n")
        finally:
            os.unlink(f.name)

    def test_large_file_head_and_tail(self):
        # Copie honnête mais bavarde : ce qui est imprimé EN FIN de sortie (verdict encadré par
        # nonce du mode exec, ligne du nonce en fin de grader.err) doit survivre à la troncature
        # — sinon verdict absent.
        with tempfile.NamedTemporaryFile("w", suffix=".out", delete=False) as f:
            f.write("tete-visible\n" + ("x" * 10000) + "\n[MOODIT] jeton=42\n")
        try:
            text = supervisor.read_capped(f.name, cap=1024)
            self.assertIn("tete-visible", text)
            self.assertIn("[MOODIT] jeton=42", text)
            # Texte exact lu par execution-service (ExecutionService.SUPERVISOR_TRUNCATION_MARKER) :
            # un dump SQL de phase 1 tronqué est refusé, au lieu d'être noté amputé de son milieu.
            self.assertIn("(sortie tronquée au milieu", text)
        finally:
            os.unlink(f.name)


class SignatureFormsTest(unittest.TestCase):
    """Revue #246 : écritures légitimes qui n'étaient pas reconnues, d'où « aucune fonction
    exploitable » ou un bouchon faux — 0 (voire faux verdict muet) sur une réponse juste."""


    def test_rust_trait_impl_and_default_methods(self):
        src = ("pub trait Forme {\n    fn aire(&self) -> i32;\n"
               "    fn double_aire(&self) -> i32 { 2 * self.aire() }\n}\n"
               "pub struct Carre { c: i32 }\n"
               "impl Carre {\n    pub fn new(c: i32) -> Self { Carre { c } }\n}\n"
               "impl Forme for Carre {\n    fn aire(&self) -> i32 { self.c * self.c }\n}\n")
        api = {t: (c, m) for t, c, m in supervisor.rust_object_api(src)}
        names = {m[1] for m in api["Carre"][1]}
        self.assertEqual({"aire", "double_aire"}, names)
        self.assertEqual(["Forme"], supervisor.rust_implemented_traits(src))
        server = supervisor.rust_server_source([], src, supervisor.rust_object_api(src))
        self.assertIn("use crate::Forme as _;", server)
        # Sans trait : aucune importation, le gabarit reste valide.
        self.assertNotIn("as _;", supervisor.rust_server_source([("i32", "f", [])], "fn f() -> i32 { 1 }"))


    def test_c_server_neutralizes_submitted_keyword_macros(self):
        for server in (supervisor.c_server_source([("int", "f", ["int"])], "#define int long long\n"),
                       supervisor.cpp_server_source(cpp_model(), "#define int long long\n")):
            self.assertLess(server.index("#define int long long"), server.index("#undef int\n"))
            self.assertLess(server.index("#undef int\n"), server.index("moodit_lit_int"))


    def test_rust_attribute_before_fn(self):
        self.assertEqual(["doubler", "tripler"], [n for _r, n, _t in supervisor.rust_signatures(
            "#[inline] pub fn doubler(x: i32) -> i32 { 2 * x }\n"
            "#[must_use] #[inline(always)] fn tripler(x: i32) -> i32 { 3 * x }\nfn main() {}\n")])


    def test_rust_struct_with_attributes_or_restricted_visibility(self):
        for head in ("#[derive(Debug, Clone)] struct", "pub(crate) struct",
                     "#[derive(Debug)]\npub(crate) struct"):
            src = (head + " Rectangle { largeur: i32, hauteur: i32 }\n"
                   "impl Rectangle {\n    fn aire(&self) -> i32 { self.largeur * self.hauteur }\n}\n")
            with self.subTest(head=head):
                api = {t: (c, m) for t, c, m in supervisor.rust_object_api(src)}
                self.assertEqual({"aire"}, {m[1] for m in api["Rectangle"][1]})
                self.assertEqual(["largeur", "hauteur"],
                                 [f[0] for f in supervisor.rust_struct_fields(src)["Rectangle"]])
        self.assertIn("Unite", supervisor.RUST_UNIT_STRUCT.findall("#[derive(Debug)] pub(crate) struct Unite;"))

    def test_harness_mentions_ignores_comments_and_literals(self):
        # Un nom cité en commentaire faisait refuser la fonction d'aide d'une réponse juste.
        self.assertFalse(supervisor.harness_mentions(
            "// le plus grand (max) des trois\nreturn PlusGrand(1, 5, 3) == 5", "max"))
        self.assertFalse(supervisor.harness_mentions("/* abs */ return f(2) == 2;", "abs"))
        self.assertFalse(supervisor.harness_mentions('return s == "max" && r == `abs`', "max"))
        self.assertTrue(supervisor.harness_mentions("return max(f(1), 2) == 2 // max", "max"))

    def test_java_default_method_through_a_parent_interface(self):
        polygone = ('Compiled from "S.java"\ninterface Polygone extends Forme, java.io.Serializable {\n}\n')
        self.assertEqual(["Forme", "java.io.Serializable"],
                         supervisor.java_header(polygone)["implements"])
        javap = "\n".join([
            'Compiled from "S.java"', "interface Forme {", "  public abstract int aire();",
            "  public default int doubleAire();", "}",
            'Compiled from "S.java"', "interface Polygone extends Forme, java.io.Serializable {", "}",
            'Compiled from "S.java"', "class Carre implements Polygone {", "  Carre();",
            "  public int aire();", "}", ""])
        _, shapes, _, _ = supervisor.java_api_model(javap, "Carre", "")
        by = {s["name"]: s for s in shapes}
        # Polygone hérite de Forme, et garde l'interface du JDK sans méthode à relayer.
        self.assertEqual(["Forme", "java.io.Serializable"], by["Polygone"]["implements"])
        self.assertEqual(["Polygone"], by["Carre"]["implements"])
        # La méthode `default` est relayée par l'interface (corps), pas recopiée dans Carre.
        self.assertIn(("doubleAire", ()), by["Forme"]["defaults"])
        self.assertNotIn("doubleAire", [m[1] for m in by["Carre"]["methods"]])
        self.assertIn("doubleAire", [m[1] for m in by["Polygone"]["impl"]])

    def test_java_interface_default_methods(self):
        iface = ('Compiled from "S.java"\ninterface Forme {\n  public abstract int aire();\n'
                 '  public default int doubleAire();\n}\n')
        _, shapes, _, _ = supervisor.java_api_model(iface, "Forme", "")
        forme = shapes[0]
        self.assertEqual("interface", forme["kind"])
        self.assertEqual([("int", "aire", []), ("int", "doubleAire", [])], forme["methods"])
        self.assertEqual({("doubleAire", ())}, forme["defaults"])
        stub = supervisor.java_stub_file("Forme", [], shapes)
        self.assertIn("public interface Forme {", stub)
        self.assertIn("    public int aire();", stub)
        self.assertIn("public default int doubleAire() {", stub)
        self.assertIn('MooditRpc.minteger(MooditRpc.poignee(this), "doubleAire()"', stub)
        self.assertEqual(["Forme", "java.lang.Comparable<Cube>"], supervisor.java_header(
            "class Cube extends Carre implements Forme, java.lang.Comparable<Cube> {\n")["implements"])

class IsolationInvariantsTest(unittest.TestCase):
    """Revue #246 : ces propriétés de cloisonnement pouvaient régresser sans qu'aucun test
    unitaire ne rougisse (seuls les tests d'intégration contre les images les voyaient)."""

    def test_grader_runs_under_its_own_uid(self):
        self.assertNotEqual(supervisor.grader_uid(), supervisor.STUDENT_UID)
        calls = []
        with unittest.mock.patch.object(supervisor, "mark_oom_victim"), \
                unittest.mock.patch.object(supervisor, "resource", create=True), \
                unittest.mock.patch.object(supervisor.os, "setsid", create=True), \
                unittest.mock.patch.object(supervisor.os, "setgroups", create=True), \
                unittest.mock.patch.object(supervisor.os, "setgid", create=True,
                                           side_effect=lambda g: calls.append(("gid", g))), \
                unittest.mock.patch.object(supervisor.os, "setuid", create=True,
                                           side_effect=lambda u: calls.append(("uid", u))):
            supervisor.demote_grader()
        self.assertEqual([("gid", supervisor.grader_uid()), ("uid", supervisor.grader_uid())], calls)

    def signals_set_by(self, preexec):
        """Appels de signal.signal faits par un preexec_fn, sans rien changer au processus de
        test (setuid, setsid, rlimits et filtre remplacés ; SIGXFSZ créé hors Linux)."""
        calls = []
        with unittest.mock.patch.multiple(
                supervisor.os, create=True, setsid=unittest.mock.DEFAULT,
                setgroups=unittest.mock.DEFAULT, setgid=unittest.mock.DEFAULT,
                setuid=unittest.mock.DEFAULT), \
                unittest.mock.patch.object(supervisor, "resource", unittest.mock.Mock()), \
                unittest.mock.patch.object(supervisor, "mark_oom_victim"), \
                unittest.mock.patch.object(supervisor, "install_student_filter"), \
                unittest.mock.patch.object(supervisor.signal, "SIGXFSZ", 25, create=True), \
                unittest.mock.patch.object(supervisor.signal, "signal",
                                           lambda *a: calls.append(a)):
            preexec()
        return calls

    def test_grader_ignores_sigxfsz_student_does_not(self):
        # Popen remet SIGXFSZ à SIG_DFL avant le preexec : sans ce SIG_IGN, un noteur C/C++/Rust
        # qui dépassait FSIZE_LIMIT sur grader.err mourait (-25) au lieu de recevoir EFBIG.
        self.assertEqual(self.signals_set_by(supervisor.demote_grader),
                         [(25, supervisor.signal.SIG_IGN)])
        self.assertEqual(self.signals_set_by(supervisor.demote_student), [])

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("head"),
                         "SIGXFSZ et RLIMIT_FSIZE : Linux ; couvert en CI")
    def test_ignored_sigxfsz_turns_file_size_overflow_into_efbig(self):
        # `head` (pas Python, qui ignore déjà SIGXFSZ à son démarrage) écrit au-delà de la
        # rlimit : tué par SIGXFSZ sans ignore_file_size_signal, sorti en erreur EFBIG avec.
        import resource

        def capped(ignore):
            def preexec():
                resource.setrlimit(resource.RLIMIT_FSIZE, (4096, 4096))
                if ignore:
                    supervisor.ignore_file_size_signal()
            with tempfile.TemporaryDirectory() as d, \
                    open(os.path.join(d, "grader.err"), "wb") as err:
                return subprocess.run(["head", "-c", "65536", "/dev/zero"], stdout=err,
                                      stderr=subprocess.DEVNULL, preexec_fn=preexec).returncode
        self.assertEqual(capped(False), -25)
        self.assertEqual(capped(True), 1)

    @unittest.skipUnless(os.name == "posix", "modes POSIX ; couvert en CI (Linux)")
    def test_private_file_is_0600_from_creation(self):
        directory = tempfile.mkdtemp()
        try:
            path = os.path.join(directory, "noteur.c")
            old = os.umask(0)
            try:
                supervisor.write_private(path, "secret")
            finally:
                os.umask(old)
            self.assertEqual(0o600, stat.S_IMODE(os.stat(path).st_mode))
        finally:
            supervisor.remove_tree(directory)

    def test_sources_are_locked_root_0700(self):
        directory = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(directory, "sous"))
            open(os.path.join(directory, "sous", "harnais_rpc.c"), "w").close()
            with unittest.mock.patch.object(supervisor.os, "chown", create=True) as chown, \
                    unittest.mock.patch.object(supervisor.os, "chmod") as chmod:
                supervisor.lock_sources(directory)
            modes = {call.args[1] for call in chmod.call_args_list}
            self.assertEqual({0o700}, modes)
            self.assertEqual(3, len(chmod.call_args_list))   # racine, dossier, fichier
            # Propriétaire root : un chown vers l'UID étudiant laisserait le harnais lisible.
            self.assertEqual({(0, 0)}, {call.args[1:3] for call in chown.call_args_list})
            self.assertEqual(3, len(chown.call_args_list))
        finally:
            supervisor.remove_tree(directory)

    def test_grader_dirs_are_never_built_in_the_student_work_dir(self):
        # Sous work/ (à l'étudiant), le dossier du noteur redevenait renommable par le code noté.
        import inspect
        for function in (supervisor.run_java_rpc, supervisor.finish_rpc_pair):
            source = inspect.getsource(function)
            # Dans le dossier PRIVÉ du noteur (GRADER_PRIVATE), hors du cwd du code soumis.
            self.assertIn("grader_dir(private", source, function.__name__)
            self.assertNotIn("grader_dir(work", source, function.__name__)

    def test_every_case_source_is_locked_before_the_first_case_runs(self):
        import inspect
        source = inspect.getsource(supervisor.main)
        lock = source.index('lock_src_dir(case_dir_of(case["index"]))')
        # Avant le MÉLANGE et la boucle des cas, pas seulement avant execute_case : déplacé dans
        # `for case in order:`, juste avant execute_case, un cas en cours lisait le harnais des
        # cas suivants (cas cachés compris).
        self.assertLess(lock, source.index("rng.shuffle(order)"))
        self.assertLess(lock, source.index("for case in order:"))
        self.assertLess(lock, source.index("execute_case("))


class InheritanceTest(unittest.TestCase):
    """Revue #246 : une méthode héritée et non redéfinie manquait au bouchon (Java, C#, C++) —
    `new Carre(3).aire()` ne compilait pas, 0 pour l'étudiant qui hérite au lieu de redéfinir."""

    def test_inherit_instance_methods(self):
        apis = {"Forme": ([["int"]], [("int", "aire", []), ("int", "cote", ["int"])]),
                "Carre": ([["int"]], [("int", "cote", ["int"])]),
                "Cube": ([["int"]], []),
                "A": ([], [("int", "a", [])]), "B": ([], [])}
        parents = {"Carre": "Forme", "Cube": "Carre", "Forme": None, "A": "B", "B": "A",
                   "Seule": "Inconnue"}
        merged = supervisor.inherit_instance_methods(apis, parents)
        # Redéfinie : celle de la classe, une seule fois ; héritée : ajoutée après les siennes.
        self.assertEqual([("int", "cote", ["int"]), ("int", "aire", [])], merged["Carre"])
        # Sur deux niveaux.
        self.assertEqual([("int", "cote", ["int"]), ("int", "aire", [])], merged["Cube"])
        self.assertEqual([("int", "aire", []), ("int", "cote", ["int"])], merged["Forme"])
        # Chaîne circulaire : s'arrête, sans boucle infinie.
        self.assertEqual([("int", "a", [])], merged["B"])
        # Mère hors du code soumis : rien à ajouter.
        self.assertNotIn("Seule", merged)

    def test_java_superclass(self):
        extends = lambda text: supervisor.java_header(text)["extends"]
        self.assertEqual("Forme", extends(
            'Compiled from "S.java"\nclass Carre extends Forme {\n  Carre(int);\n}\n'))
        self.assertEqual("Outer$Base", extends(
            "public final class Outer$Inner extends Outer$Base implements X {\n}\n"))
        self.assertIsNone(extends("class Forme {\n  int aire();\n}\n"))
        # Classe GÉNÉRIQUE : sa mère est lue, sa borne de type n'en est pas une.
        self.assertEqual("java.util.ArrayList<T>", extends(
            "class Compteur<T> extends java.util.ArrayList<T> {\n}\n"))
        self.assertEqual("Base", extends(
            "class B<T extends java.lang.Comparable<T>> extends Base {\n}\n"))
        self.assertIsNone(extends("class B<T extends Base2> {\n}\n"))
        self.assertEqual("<T extends Base2>", supervisor.java_header(
            "class B<T extends Base2> {\n}\n")["tparams"])


class RemoveTreeTest(unittest.TestCase):
    """Revue #246 : shutil.rmtree, récursif sous le Python des images, levait RecursionError sur
    une arborescence profonde que le code soumis crée en quelques millisecondes — le superviseur
    mourait sans JSON (502 « sans verdict » à la demande)."""

    def _deep(self, root, depth):
        # Comme le code soumis : mkdir puis chdir, niveau par niveau (os.makedirs est lui-même
        # récursif, et un chemin absolu dépasserait PATH_MAX).
        os.mkdir(root)
        here = os.getcwd()
        try:
            os.chdir(root)
            for _ in range(depth):
                os.mkdir("d")
                os.chdir("d")
            with open("f", "w") as f:
                f.write("x")
        finally:
            os.chdir(here)

    @unittest.skipUnless(os.name == "posix", "chemins profonds POSIX ; couvert en CI (Linux)")
    def test_deep_tree_removed_without_raising(self):
        for remover in (supervisor.remove_tree, supervisor._remove_tree_iterative):
            with self.subTest(remover=remover.__name__):
                root = tempfile.mkdtemp()
                try:
                    self._deep(os.path.join(root, "t"), 1500)
                    remover(os.path.join(root, "t"))
                    self.assertFalse(os.path.lexists(os.path.join(root, "t")))
                finally:
                    supervisor.remove_tree(root)

    @unittest.skipUnless(os.name == "posix", "chemins profonds POSIX ; couvert en CI (Linux)")
    def test_walk_tree_reaches_every_level_without_recursion(self):
        # os.walk est récursif avant Python 3.12 : un `package a.a.a…` de mille segments, que
        # javac déploie en dossiers, lui faisait lever RecursionError dans set_owner_mode_tree.
        root = tempfile.mkdtemp()
        try:
            self._deep(os.path.join(root, "t"), 1500)
            levels = list(supervisor.walk_tree(os.path.join(root, "t")))
            self.assertEqual(1501, len(levels))
            self.assertEqual(["f"], levels[-1][2])
            self.assertEqual([], list(supervisor.walk_tree(os.path.join(root, "absent"))))
        finally:
            supervisor.remove_tree(root)

    @unittest.skipUnless(os.name == "posix", "liens symboliques POSIX ; couvert en CI (Linux)")
    def test_walk_tree_lists_links_without_following_them(self):
        root = tempfile.mkdtemp()
        try:
            os.makedirs(os.path.join(root, "cible", "dedans"))
            os.makedirs(os.path.join(root, "t", "sous"))
            os.symlink(os.path.join(root, "cible"), os.path.join(root, "t", "lien"))
            walked = {r: (sorted(d), sorted(o)) for r, d, o in supervisor.walk_tree(os.path.join(root, "t"))}
            self.assertEqual((["sous"], ["lien"]), walked[os.path.join(root, "t")])
            self.assertNotIn(os.path.join(root, "t", "lien"), walked)
        finally:
            supervisor.remove_tree(root)

    @unittest.skipUnless(os.name == "posix", "liens symboliques POSIX ; couvert en CI (Linux)")
    def test_link_is_removed_not_followed_and_missing_path_is_fine(self):
        root = tempfile.mkdtemp()
        try:
            target = os.path.join(root, "cible")
            os.makedirs(target)
            with open(os.path.join(target, "garde"), "w") as f:
                f.write("x")
            link = os.path.join(root, "lien")
            os.symlink(target, link)
            supervisor.remove_tree(link)
            self.assertFalse(os.path.lexists(link))
            self.assertTrue(os.path.exists(os.path.join(target, "garde")))
            supervisor.remove_tree(os.path.join(root, "absent"))   # ne lève pas
        finally:
            shutil.rmtree(root, ignore_errors=True)


class SubstitutePlaceholdersTest(unittest.TestCase):
    def test_substitutes_in_harness_only(self):
        # Le fichier ETUDIANT n'est jamais reecrit (defense en profondeur).
        with tempfile.TemporaryDirectory() as case_dir:
            src = os.path.join(case_dir, "src")
            os.makedirs(src)
            for ident in ("harnais_rpc.c", "solution.c"):
                with open(os.path.join(src, ident), "w", encoding="utf-8") as f:
                    f.write("a=__MOODIT_A__; b=__MOODIT_B__;")
            supervisor.substitute_placeholders(case_dir, {"__MOODIT_A__": "7",
                                                          "__MOODIT_B__": "7"})
            with open(os.path.join(src, "harnais_rpc.c"), encoding="utf-8") as f:
                self.assertEqual(f.read(), "a=7; b=7;")
            with open(os.path.join(src, "solution.c"), encoding="utf-8") as f:
                self.assertEqual(f.read(), "a=__MOODIT_A__; b=__MOODIT_B__;")


class ObjectApiTest(unittest.TestCase):
    """Lecture de l'API OBJET du code soumis, pour la notation NON FALSIFIABLE.

    Ce sont des fonctions pures, et c'est là que les erreurs coûtent le plus cher : une API mal
    lue, et le harnais du prof ne compile pas (ou, pire, un objet n'est pas proxifié)."""

    GO = ("package main\n\n"
          "type Rectangle struct {\n\tlargeur int\n\thauteur int\n}\n\n"
          "func NewRectangle(l int, h int) Rectangle {\n"
          "\treturn Rectangle{largeur: l, hauteur: h}\n}\n\n"
          "func (r Rectangle) aire() int { return r.largeur * r.hauteur }\n")

    RUST = ("struct Rectangle {\n    largeur: i32,\n    hauteur: i32,\n}\n\n"
            "impl Rectangle {\n"
            "    fn new(l: i32, h: i32) -> Rectangle {\n"
            "        Rectangle { largeur: l, hauteur: h }\n    }\n\n"
            "    fn aire(&self) -> i32 {\n        self.largeur * self.hauteur\n    }\n}\n")

    CPP = ("class Rectangle {\n    int largeur, hauteur;\npublic:\n"
           "    Rectangle(int largeur, int hauteur) : largeur(largeur), hauteur(hauteur) {}\n"
           "    int aire() { return largeur * hauteur; }\nprivate:\n"
           "    int secret() { return 1; }\n};\n\n"
           "int doubler(int n) { return n * 2; }\n")


    def test_rust_fields_and_api(self):
        self.assertEqual(supervisor.rust_struct_fields(self.RUST),
                         {"Rectangle": [("largeur", "i32"), ("hauteur", "i32")]})
        self.assertEqual(supervisor.rust_object_api(self.RUST),
                         [("Rectangle", [("new", ["i32", "i32"])], [("i32", "aire", [])])])

    def test_rust_stacks_are_named_by_rank_not_by_type(self):
        # `moodit_<type en minuscules>` : `Point` et `POINT` avaient deux piles du même nom
        # (E0308), une struct `Hexe` masquait la fonction `moodit_hexe` du serveur (E0618).
        sources = {
            "casse": ("pub struct Point { v: i32 }\nimpl Point {\n"
                      "    pub fn new(v: i32) -> Point { Point { v } }\n"
                      "    pub fn val(&self) -> i32 { self.v }\n}\n"
                      "pub struct POINT { w: i32 }\nimpl POINT {\n"
                      "    pub fn new(w: i32) -> POINT { POINT { w } }\n"
                      "    pub fn val(&self) -> i32 { self.w }\n}\n"),
            "Hexe": ("pub struct Hexe { s: String }\nimpl Hexe {\n"
                     "    pub fn new(s: String) -> Hexe { Hexe { s } }\n"
                     "    pub fn texte(&self) -> String { self.s.clone() }\n}\n"),
        }
        generated = {}
        for label, src in sources.items():
            extraction = supervisor.blank_code(src, rust=True)
            obj_list = supervisor.rust_object_api(extraction)
            fields = supervisor.rust_capture_fields(extraction)
            stacks, branches = supervisor.rust_object_dispatch(obj_list, fields)
            for rank, (typ, _, _) in enumerate(obj_list):
                self.assertIn("let mut moodit_pile_%d: Vec<crate::%s>" % (rank, typ), stacks)
            self.assertNotIn("moodit_point", stacks + branches)
            self.assertNotIn("let mut moodit_hexe", stacks)
            generated[label] = supervisor.rust_server_source(
                supervisor.rust_signatures(extraction), src, obj_list, fields)
        self.assertEqual(2, len(supervisor.rust_object_api(
            supervisor.blank_code(sources["casse"], rust=True))))
        # Compilation RÉELLE (conteneur moodit-runner-rust) ; ignorée sans rustc.
        if not shutil.which("rustc"):
            self.skipTest("rustc absent : compilation des serveurs non exécutée")
        work = tempfile.mkdtemp()
        try:
            for label, source in generated.items():
                with self.subTest(label=label):
                    path = os.path.join(work, "etu.rs")
                    with open(path, "w", encoding="utf-8") as f:
                        f.write(source)
                    built = subprocess.run(["rustc", "--edition", "2021", "etu.rs", "-o", "etu"],
                                           cwd=work, capture_output=True, text=True, timeout=300)
                    self.assertEqual(0, built.returncode, built.stderr[-1500:])
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def test_rust_stub_and_dispatch(self):
        obj_list = supervisor.rust_object_api(self.RUST)
        field_list = supervisor.rust_struct_fields(self.RUST)
        stub_src = supervisor.rust_object_stub(obj_list, field_list)
        self.assertIn("struct Rectangle {\n    largeur: i32,\n    hauteur: i32,\n}", stub_src)
        self.assertIn('"|new|Rectangle"', stub_src)
        stacks, branches = supervisor.rust_object_dispatch(obj_list, field_list)
        self.assertIn("let mut moodit_pile_0: Vec<crate::Rectangle>", stacks)
        self.assertIn('"new|Rectangle" =>', branches)
        self.assertIn('"new|Rectangle::new" =>', branches)
        self.assertIn('"method|Rectangle.aire" =>', branches)
        self.assertNotIn("unsafe", stub_src + stacks + branches)


class TypeAndIdiomGenerationTest(unittest.TestCase):
    """Types de retour et idiomes que la première version du générateur ne savait pas produire.

    Chacun rendait « Échec de compilation » à un étudiant dont le code était juste : ce sont les
    régressions les plus coûteuses du chemin non falsifiable, et aucune n'était mesurée."""


    def test_rust_method_passes_its_arguments(self):
        obj_list = [("Compteur", [], [("i32", "plus", ["i32"])])]
        field_list = {"Compteur": [("valeur", "i32")]}
        _, branches = supervisor.rust_object_dispatch(obj_list, field_list)
        self.assertIn("let a0 =", branches)
        self.assertIn(".plus(a0)", branches)

    def test_rust_single_new_arm_per_key(self):
        # Un type à champs capturés ET doté d'un constructeur recevait deux bras identiques ;
        # le second, inatteignable, valait un avertissement `unreachable_patterns`.
        obj_list = [("Rectangle", [("new", ["i32", "i32"])], [("i32", "aire", [])])]
        field_list = {"Rectangle": [("largeur", "i32"), ("hauteur", "i32")]}
        _, branches = supervisor.rust_object_dispatch(obj_list, field_list)
        self.assertEqual(branches.count('"new|Rectangle::new" =>'), 1)
        self.assertEqual(branches.count('"new|Rectangle" =>'), 1)


    def test_double_keeps_its_precision(self):
        # `%g` s'arrête à 6 chiffres significatifs, pour les arguments COMME pour les retours :
        # 3.14159265 arrivait tronqué et une réponse juste était notée fausse.
        self.assertEqual(supervisor.C_TYPES["double"], "%.17g")
        stub_src = supervisor.c_grader_source([("double", "moyenne", ["double", "double"])],
                                             "return 1;", "N")
        self.assertIn("%.17g", stub_src)
        # Aucun `%g` nu (`%.17g` ne contient pas cette sous-chaîne).
        self.assertNotIn("%g", stub_src)

    def test_rust_string_sent_as_hex(self):
        # Le fil est à champs séparés par « | », une ligne par message : un « | » dans la valeur
        # décalait tout l'appel.
        self.assertEqual(supervisor.rust_send_args(["String"]), ' + "|" + &moodit_hexe(&a0)')
        self.assertEqual(supervisor.rust_send_args(["i32"]), ' + "|" + &a0.to_string()')
        grader_dir = supervisor.rust_grader_source([("String", "copie", ["String"])], "true", "N")
        self.assertIn("moodit_hexe(&a0)", grader_dir)
        self.assertIn("moodit_dehexe(&brut)", grader_dir)
        server = supervisor.rust_server_source([("String", "copie", ["String"])], "fn copie() {}")
        self.assertIn("moodit_dehexe(args.next()", server)
        self.assertIn("moodit_hexe(&crate::copie(a0))", server)

    def test_rust_captured_string_field_sent_as_hex(self):
        obj_list = [("Personne", [], [("String", "carte", [])])]
        field_list = {"Personne": [("nom", "String"), ("age", "i32")]}
        stub_src = supervisor.rust_object_stub(obj_list, field_list)
        # Le lecteur d'en face déhexe : un champ String envoyé en clair revenait mutilé.
        self.assertIn("&moodit_hexe(&self.nom)", stub_src)
        self.assertIn("&self.age.to_string()", stub_src)

    def test_rust_module_struct_with_private_fields_is_not_captured(self):
        # Forme encapsulée du Rust Book : champs privés d'un `mod`, invisibles du serveur.
        source = ("mod geo {\n    pub struct Point { x: i32, y: i32 }\n"
                  "    impl Point {\n        pub fn new(x: i32, y: i32) -> Self { Point { x, y } }\n"
                  "        pub fn somme(&self) -> i32 { self.x + self.y }\n    }\n}\nuse geo::Point;\n")
        self.assertNotIn("Point", supervisor.rust_struct_fields(source))
        public = source.replace("{ x: i32, y: i32 }", "{ pub x: i32, pub y: i32 }")
        self.assertEqual([("x", "i32"), ("y", "i32")], supervisor.rust_struct_fields(public)["Point"])
        # Fonction PRIVÉE de l'`impl` d'un type de module : non relayée (E0624 au serveur).
        helper = public.replace("        pub fn somme(&self)",
                                "        fn carre_x(&self) -> i32 { self.x * self.x }\n        pub fn somme(&self)")
        api = {t: [m[1] for m in methods] for t, _, methods in supervisor.rust_object_api(helper)}
        self.assertIn("somme", api["Point"])
        self.assertNotIn("carre_x", api["Point"])
        # `pub(super)` dans un module de PREMIER niveau : visible de la racine, donc relayé.
        sup = source.replace("{ x: i32, y: i32 }", "{ pub(super) x: i32, pub(super) y: i32 }") \
                    .replace("pub fn", "pub(super) fn")
        self.assertEqual([("x", "i32"), ("y", "i32")], supervisor.rust_struct_fields(sup)["Point"])
        api = {t: [m[1] for m in methods] for t, _, methods in supervisor.rust_object_api(sup)}
        self.assertIn("somme", api.get("Point", []))
        # Module IMBRIQUÉ (profondeur 2) : `pub(in crate)` vaut `pub(crate)`, relayé ;
        # `pub(super)` ne remonte qu'à `a`, invisible du serveur.
        deep = ("mod a { pub mod b {\n    pub struct P { pub(in crate) x: i32 }\n"
                "    impl P { pub fn new(x: i32) -> P { P { x } }\n"
                "             pub(in crate) fn double(&self) -> i32 { self.x * 2 }\n"
                "             pub(super) fn cache(&self) -> i32 { 0 } } } }\nuse a::b::P;\n")
        self.assertEqual([("x", "i32")], supervisor.rust_struct_fields(deep)["P"])
        api = {t: [m[1] for m in methods] for t, _, methods in supervisor.rust_object_api(deep)}
        self.assertIn("double", api.get("P", []))
        self.assertNotIn("cache", api.get("P", []))

    def test_rust_grader_reads_returns_strictly(self):
        # `unwrap_or_default` lisait `"faux"` (méthode soumise qui rend String au lieu de l'i32
        # de l'énoncé) comme 0 : `valeur() == 0` réussissait sur un code faux.
        for obj_list, fields in (([("Compteur", [("new", [])], [("i32", "valeur", [])])], None),
                                 ([("Point", [], [("bool", "nul", [])])], {"Point": [("x", "i32")]}),
                                 # Constructeur ET champs capturés : lecture `moodit_c_x`.
                                 ([("Point", [("new", ["i32"])], [("bool", "nul", [])])],
                                  {"Point": [("x", "i32")]})):
            stub_src = supervisor.rust_object_stub(obj_list, fields)
            self.assertNotIn("unwrap_or_default", stub_src)
            self.assertIn('expect("[MOODIT]', stub_src)
        self.assertRegex(stub_src, r'let moodit_c_x = .*expect\("\[MOODIT\] valeur illisible"\)')


    def test_csharp_double_exact_round_trip(self):
        # Le format « G » par défaut n'est pas garanti exact. Et c'est « G17 », pas « R » : la
        # documentation .NET déconseille R pour l'aller-retour d'un double, et le runner tourne
        # sur mono, le runtime le plus ancien du parc.
        grader = supervisor.cs_grader_source("return true;", "N")
        self.assertIn('if (v is double) { return "d" + ((double) v).ToString("G17", INV); }', grader)
        self.assertIn('if (v is float) { return "f" + ((float) v).ToString("G9", INV); }', grader)
        server = supervisor.cs_server_source()
        self.assertIn('return "d" + ((double) v).ToString("G17", INV);', server)
        self.assertIn('return "f" + ((float) v).ToString("G9", INV);', server)

    def test_rust_associated_or_nested_function_is_not_free(self):
        # Une `fn` indentée vit dans un `impl` ou dans une autre fonction : l'aiguillage généré
        # l'appelait au niveau module, où le nom n'existe pas, et le programme de l'étudiant ne
        # compilait plus. Même défaut qu'en C++, où cpp_class_spans le ferme déjà.
        source = ("struct Rect { c: i32 }\n\n"
                  "impl Rect {\n"
                  "    fn double(x: i32) -> i32 { x * 2 }\n"
                  "}\n\n"
                  "fn calcule(n: i32) -> i32 {\n"
                  "    fn aide(k: i32) -> i32 { k + 1 }\n"
                  "    aide(n)\n"
                  "}\n")
        self.assertEqual(supervisor.rust_signatures(source), [("i32", "calcule", ["i32"])])
        server = supervisor.rust_server_source(supervisor.rust_signatures(source), source)
        for absent in ('"double" =>', '"aide" =>'):
            self.assertNotIn(absent, server)

    def test_rust_mutable_receiver_excludes_field_capture(self):
        # Pendant du filtre Go : l'objet reconstruit à chaque appel perdrait la modification EN
        # SILENCE, donc une réponse juste serait notée fausse sans diagnostic.
        source = ("struct Compteur { valeur: i32 }\n\n"
                  "impl Compteur {\n"
                  "    fn ajoute(&mut self, n: i32) -> i32 { self.valeur += n; self.valeur }\n"
                  "}\n")
        self.assertEqual(supervisor.rust_mut_receivers(source), {"Compteur"})
        self.assertEqual(supervisor.rust_capture_fields(source), {})
        # Sans constructeur ET avec méthode mutante : pas proxifié du tout, plutôt qu'un faux
        # verdict. Le harnais ne compile pas, et le prof le voit.
        self.assertEqual(supervisor.rust_object_api(source), [])

    def test_rust_immutable_receiver_keeps_field_capture(self):
        source = ("struct Rectangle { largeur: i32, hauteur: i32 }\n\n"
                  "impl Rectangle {\n"
                  "    fn aire(&self) -> i32 { self.largeur * self.hauteur }\n"
                  "}\n")
        self.assertEqual(supervisor.rust_mut_receivers(source), set())
        self.assertIn("Rectangle", supervisor.rust_capture_fields(source))

    def test_java_error_reply_carries_the_id(self):
        # Le noteur n'accepte qu'une ligne portant l'identifiant de SON appel : sans lui, une
        # exception du code soumis n'était jamais consommée et le couple s'attendait jusqu'au
        # temps limite. Les cinq autres langages tenaient déjà cet invariant.
        server = supervisor.java_server_source(["Solution"])
        self.assertIn('"{\\"ok\\":false,\\"id\\":\\""', server)
        self.assertIn('entre(ligne, "\\"id\\":\\"", "\\"")', server)

    def test_single_conversion_table_per_language(self):
        # Cause racine de trois tours de correctifs : une table dupliquée reste en arrière au
        # changement d'invariant suivant. Le garde-fou utile n'est pas « ce générateur-là utilise
        # la table » mais « il n'existe AUCUNE table littérale hors des constantes ».
        for t in supervisor.RUST_CONV:
            expected = supervisor.RUST_CONV[t] % 'args.next().unwrap_or("")'
            self.assertIn(expected,
                          supervisor.rust_server_source([("i32", "f", [t])], "fn f() {}"))
        for t, reader in supervisor.C_READ.items():
            self.assertIn("%s(moodit_valeur(id))" % reader,
                          supervisor.c_grader_source([(t, "f", [])], "return 1;", "N"))
        with open(supervisor.__file__, encoding="utf-8") as f:
            source = f.read()
        # Une seule DÉFINITION par table, et aucune copie littérale ailleurs.
        for fingerprint in ('"long": "atol"', '"bool": "%s.parse::<bool>'):
            self.assertEqual(source.count(fingerprint), 1, fingerprint)


    # Liste UNIQUE des répartiteurs. Ajouter un langage sans tenir l'invariant fait échouer la
    # CI : c'est le seul garde-fou qui ferme vraiment le motif « invariant tenu presque partout »,
    # celui qui a produit quatre des cinq tours de correctifs de cette série.
    DISPATCHERS = (
        ("java", lambda: supervisor.java_server_source(["Solution"])),
        ("go", lambda: open(supervisor.GO_RT, encoding="utf-8").read()),
        ("rust", lambda: supervisor.rust_server_source([("i32", "f", [])], "fn f() {}")),
        ("rust objets", lambda: supervisor.rust_server_source(
            [], "struct R { c: i32 }", [("R", [], [("i32", "m", [])])], {"R": [("c", "i32")]})),
        ("csharp", lambda: supervisor.cs_server_source()),
        ("c", lambda: supervisor.c_server_source([("int", "f", [])], "int f(void){return 1;}")),
        ("cpp", lambda: supervisor.cpp_server_source(cpp_model(), CPP_SRC)),
    )

    def test_every_reply_is_self_framed(self):
        """Le stdout du code noté EST le canal de réponse, et il partage son tampon.

        Une dernière écriture non terminée par un saut de ligne (`print(…, end="")`, `print!`,
        `System.out.print`) se collait au DÉBUT de la ligne de réponse, qui n'était alors plus
        reconnue : le couple s'attendait jusqu'au temps limite, et une réponse JUSTE était notée
        « Interrompu ». Un saut de ligne AVANT la réponse referme la ligne partielle, qui devient
        du bruit à part entière. L'invariant est vérifié sur CHAQUE site de réponse de CHAQUE
        répartiteur : il ne valait, au départ, que sur un seul des neuf."""
        import re as _re
        # Chaque langage du superviseur a son répartiteur dans la liste : un langage ajouté sans
        # entrée échoue ici, au lieu d'échapper à l'invariant.
        listed = {ident.split()[0] for ident, _ in self.DISPATCHERS}
        self.assertEqual(set(supervisor.RUNNERS), listed)
        # Les écritures sur l'ERREUR standard ne sont pas des réponses : ce sont des diagnostics,
        # et le noteur ne les lit pas comme telles (`stderr`, `os.Stderr`, `eprintln!`,
        # `System.err`, `Console.Error`). TOUTES les formes d'écriture sur la sortie standard sont
        # cherchées, `…ln`/`WriteLine` comprises : limité à `print`/`Write`, le motif laissait
        # échapper un site réécrit `Console.Out.WriteLine(reponse)` (sans saut de ligne AVANT).
        emitted = _re.compile(
            r"(?P<call>System[.]out[.]print(?:ln|f)?|fmt[.]F?Print(?:ln|f)?|\bprint(?:ln)?!"
            r"|\b(?:sortie|os[.]Stdout)[.]WriteString"
            r"|\bwrite(?:ln)?!|Console[.](?:Out[.])?Write(?:Line)?"
            r"|\b(?:moodit_)?(?:printf|puts|fputs|fprintf|putchar|fputc|fwrite))[(]")
        for ident, factory in self.DISPATCHERS:
            source = factory()
            sites = [l.strip() for l in source.splitlines()
                     if emitted.search(l) and "stderr" not in l.lower() and "__asm__" not in l]
            self.assertTrue(sites, "aucun site de réponse trouvé en " + ident)
            for site in sites:
                # Le PREMIER argument émis — l'expression entière (`"\n" + reponse + "\n"`) ou la
                # chaîne de format (`"\n%s|ok|%d\n"`, `"\n{}\n"`) — doit COMMENCER par un saut
                # de ligne (il referme une ligne partielle du code soumis, l'objet du test) et
                # FINIR par un (la réponse est une ligne entière). Chercher un `\n` dans les
                # premiers caractères ne voyait pas l'absence du premier : le `\n` final d'un
                # format court suffisait à rendre le test vert.
                call = emitted.search(site)
                # Une forme `…ln`/`WriteLine` ajoute son saut de ligne APRÈS, jamais avant : elle
                # n'a pas sa place sur un site de réponse (le `"\n"` explicite en tête l'est).
                self.assertFalse(call.group("call").endswith(("ln", "Line", "ln!")),
                                 "forme …ln sur un site de réponse en %s : %s" % (ident, site))
                emitted_arg = self.first_argument(site[call.end():])
                self.assertTrue(emitted_arg.startswith('"' + chr(92) + "n"),
                                "réponse sans saut de ligne AVANT en %s : %s" % (ident, site))
                self.assertTrue(emitted_arg.endswith(chr(92) + 'n"'),
                                "réponse sans saut de ligne APRÈS en %s : %s" % (ident, site))

    @staticmethod
    def first_argument(rest):
        """Premier argument d'un appel, `rest` commençant juste après sa parenthèse ouvrante :
        jusqu'à la première virgule ou parenthèse fermante de premier niveau hors littéral."""
        depth, quoted, i = 0, False, 0
        while i < len(rest):
            c = rest[i]
            if quoted:
                if c == chr(92):
                    i += 1
                elif c == '"':
                    quoted = False
            elif c == '"':
                quoted = True
            elif c == "(":
                depth += 1
            elif c == ")" and depth:
                depth -= 1
            elif c in ",)":
                break
            i += 1
        return rest[:i].strip()

    def test_depth_ignores_literals_and_comments(self):
        # Un comptage naïf se faisait déséquilibrer par une accolade en littéral, et toutes les
        # fonctions suivantes passaient pour imbriquées : un code CORRECT rendait « aucune
        # fonction exploitable ». C'était une régression du correctif précédent.
        branches = [
            ("littéral de caractère", "fn ouvrante(c: char) -> bool { c == '{' }\n"
                                      "fn doubler(n: i32) -> i32 { n * 2 }\n"),
            ("littéral fermant", "fn fermante(c: char) -> bool { c == '}' }\n"
                                 "fn doubler(n: i32) -> i32 { n * 2 }\n"),
            ("chaîne", 'fn motif() -> String { String::from("{x}") }\n'
                       "fn doubler(n: i32) -> i32 { n * 2 }\n"),
            ("commentaire ligne", "// un { dans un commentaire\n"
                                  "fn doubler(n: i32) -> i32 { n * 2 }\n"),
            ("commentaire bloc", "/* { et } */\nfn doubler(n: i32) -> i32 { n * 2 }\n"),
            ("chaîne brute", 'fn brut() -> String { String::from(r#"{"a": 1}"#) }\n'
                             "fn doubler(n: i32) -> i32 { n * 2 }\n"),
        ]
        for ident, source in branches:
            idents = [n for _, n, _ in supervisor.rust_signatures(source)]
            self.assertIn("doubler", idents, ident)
        # Et le filtre de premier niveau tient toujours.
        nested = ("impl Rect {\n    fn associee(x: i32) -> i32 { x }\n}\n"
                    "fn doubler(n: i32) -> i32 { n * 2 }\n")
        self.assertEqual([n for _, n, _ in supervisor.rust_signatures(nested)], ["doubler"])


    def test_rpc_verdict_fails_closed(self):
        # Le nonce ne vaut verdict que s'il occupe UNE LIGNE ENTIERE du stderr du noteur : en
        # sous-chaine, le relais d'un message d'erreur choisi par l'etudiant suffisait a
        # transformer toute fuite du nonce en « reussi ». La sonde exacte de la revue :
        self.assertEqual(supervisor.rpc_verdict(
            "1234567890123",
            "[MOODIT] harnais: appel refuse par le code soumis : 1234567890123" + chr(10),
            "")[0], False)
        self.assertEqual(supervisor.rpc_verdict("N", "bruit N bruit", "")[0], False)
        # La forme EMISE par les noteurs — le nonce encadre de sauts de ligne — passe, avec ou
        # sans retour chariot de fin (tubes Windows ou non).
        self.assertEqual(supervisor.rpc_verdict(
            "N", "contexte" + chr(10) + "N" + chr(10), ""), (True, None))
        self.assertEqual(supervisor.rpc_verdict(
            "N", "N" + chr(13) + chr(10), ""), (True, None))
        # Sans nonce : échec, quoi qu'il arrive — noteur planté, jeton non armé, flux vide.
        passed, detail = supervisor.rpc_verdict("N", "", "")
        self.assertFalse(passed)
        self.assertEqual(detail, "Le harnais a renvoyé faux")
        self.assertEqual(supervisor.rpc_verdict("", "N", "")[0], False)
        # Le motif vient du NOTEUR en priorité : présenter le stderr de l'étudiant désignait le
        # mauvais fautif, et c'est lui qui en choisissait le texte.
        self.assertEqual(
            supervisor.rpc_verdict("N", "[MOODIT] harnais: oups\n", "mon message")[1],
            "[MOODIT] harnais: oups")
        self.assertEqual(supervisor.rpc_verdict("N", "", "trace etudiant")[1], "trace etudiant")


class VisibilityNotRequiredTest(unittest.TestCase):
    """Un membre sans modificateur est l'ecriture la plus COURANTE d'un exercice.

    En C# un membre de classe est prive par defaut, en Java il a la visibilite du paquet :
    exiger `public` mettait en echec une soumission JUSTE. Le serveur sait invoquer ces
    membres des deux cotes (reflexion `NonPublic` en C#, `getDeclared*` + `setAccessible`
    en Java), donc l'extraction ne doit pas etre plus severe que lui — c'est cet ECART qui
    est teste ici, et il avait deja ete introduit une fois : la relaxation des statiques
    avait oublie le serveur C# et tout le chemin objet."""

    CS = ("class Rectangle {\n"
          "    int largeur;\n"
          "    int hauteur;\n"
          "    Rectangle(int largeur, int hauteur) {\n"
          "        this.largeur = largeur; this.hauteur = hauteur;\n"
          "    }\n"
          "    int Aire() { return largeur * hauteur; }\n"
          "    public int Perimetre() { return 2 * (largeur + hauteur); }\n"
          "    static int Zero() { return 0; }\n"
          "}\n"
          "class Prog {\n"
          "    static void Main() {\n"
          "        var r = new Rectangle(3, 4);\n"
          "    }\n"
          "}\n")

    JAVAP = ("Compiled from \"Rectangle.java\"\n"
             "class Rectangle {\n"
             "  int largeur;\n"
             "  int hauteur;\n"
             "  Rectangle(int, int);\n"
             "  int aire();\n"
             "  private int secret();\n"
             "  public int perimetre();\n"
             "  static int doubler(int);\n"
             "}\n")

    def test_java_static_without_modifier_is_extracted(self):
        method_list, _, _, _ = supervisor.java_api_model(self.JAVAP, "Rectangle", "")
        self.assertEqual(method_list, [("int", "doubler", ["int"])])

    def test_java_object_api_without_modifier(self):
        _, shapes, _, _ = supervisor.java_api_model(self.JAVAP, "Rectangle", "")
        rect = shapes[0]
        self.assertEqual(rect["name"], "Rectangle")
        self.assertEqual(rect["ctors"], [["int", "int"]])
        method_list = rect["methods"]
        self.assertEqual(sorted(n for _, n, _ in method_list),
                         ["aire", "perimetre", "secret"])
        # Un CHAMP (`int largeur;`) n'a pas de parenthese : il ne doit pas devenir une methode.
        self.assertNotIn("largeur", [n for _, n, _ in method_list])
        self.assertNotIn("doubler", [n for _, n, _ in method_list])

class InsignificantModifiersTest(unittest.TestCase):
    """`final`, `synchronized`, `override`, `protected internal` : du code LEGAL.

    Les enumerer de travers refusait une soumission CORRECTE — aucun bouchon genere, donc
    « aucune fonction exploitable » ou un harnais qui ne compile pas, et 0 avec un message qui
    ne designe pas la cause. Ces tests fixent les formes acceptees ET les deux pieges de la
    relaxation : `static` doit continuer de choisir le chemin (fonction ou objet), et un APPEL
    ne doit jamais passer pour une declaration."""

    def test_java_static_with_final(self):
        javap = ("class Solution {\n"
                 "  static final int doubler(int);\n"
                 "  public static final int tripler(int);\n"
                 "}\n")
        method_list, _, _, _ = supervisor.java_api_model(javap, "Solution", "")
        self.assertEqual(sorted(n for _, n, _ in method_list), ["doubler", "tripler"])

    def test_java_instance_with_final_and_synchronized(self):
        javap = ("class Rectangle {\n"
                 "  Rectangle(int, int);\n"
                 "  final int aire();\n"
                 "  synchronized int perimetre();\n"
                 "  static int zero();\n"
                 "}\n")
        _, shapes, _, _ = supervisor.java_api_model(javap, "Rectangle", "")
        self.assertEqual(shapes[0]["ctors"], [["int", "int"]])
        method_list = shapes[0]["methods"]
        self.assertEqual(sorted(n for _, n, _ in method_list), ["aire", "perimetre"])
        # `static` reste DECISIF : une statique proxifiee comme methode d'instance ferait
        # appeler une poignee qui n'existe pas.
        self.assertNotIn("zero", [n for _, n, _ in method_list])

class SecondaryClassesTest(unittest.TestCase):
    """Le serveur cherche dans le MEME perimetre que l'extraction et que le bouchon.

    L'extraction balaie toutes les classes du code soumis et le bouchon APLATIT leurs statiques
    dans la classe principale : `Solution.doubler(5)` compile donc meme si `doubler` vit dans
    `class Outils`. Un serveur qui ne cherchait que dans la principale levait alors a
    l'execution, et une reponse JUSTE etait notee 0 — l'invariant viole par le perimetre,
    apres l'avoir ete par la visibilite."""

    def test_java_server_covers_every_class(self):
        server = supervisor.java_server_source(["Solution", "Outils", "Solution$Interne"])
        self.assertIn('new java.lang.String[] {"Solution", "Outils", "Solution$Interne"}', server)
        self.assertNotIn("__CLASSES__", server)


class CoverageCsharpTest(unittest.TestCase):
    """Formes C# légitimes non couvertes (revue #246) : structure, attribut sur la ligne d'une
    statique, statique homonyme d'une classe d'aide écrite avant la principale."""

    NL = chr(10)

    STRUCT = NL.join(["public struct Rectangle {",
                      "    private int l, h;",
                      "    public Rectangle(int l, int h) { this.l = l; this.h = h; }",
                      "    public int Aire() { return l * h; }",
                      "}", ""])

class WithoutCommentsTest(unittest.TestCase):
    """Un `class X` en commentaire ou dans une chaine ne doit leurrer NI le choix de la
    classe principale, NI la liste des typeof du serveur, NI les bouchons. Un etudiant
    qui garde une ancienne version en commentaire — reflexe courant — voyait sa
    soumission correcte echouer sur un type qu il n a pas ecrit."""

    def test_comments_and_strings_blanked(self):
        source = ("// class ligne" + chr(10) +
                  "/* class bloc */ class Solution {" + chr(10) +
                  "    static string S() { return " + chr(34) + "class chaine" + chr(34) + "; }" + chr(10) +
                  "}" + chr(10))
        cleaned = supervisor.cs_strip_comments(source)
        self.assertNotIn("ligne", cleaned)
        self.assertNotIn("bloc", cleaned)
        self.assertNotIn("chaine", cleaned)
        self.assertIn("class Solution {", cleaned)
        # Les LIGNES sont preservees : les regex ancrees en debut de ligne comptent dessus.
        self.assertEqual(cleaned.count(chr(10)), source.count(chr(10)))

    def test_verbatim_and_interpolated(self):
        # @"..." : "" echappe un guillemet, l antislash est LITTERAL (ne proteje rien).
        source = ("class Solution {" + chr(10) +
                  "    static string A() { return @" + chr(34) + "class P1 " + chr(34) + chr(34) + " suite " + chr(92) + chr(34) + "; }" + chr(10) +
                  "    static string B() { return $" + chr(34) + "class P2" + chr(34) + "; }" + chr(10) +
                  "}" + chr(10))
        cleaned = supervisor.cs_strip_comments(source)
        self.assertNotIn("P1", cleaned)
        self.assertNotIn("P2", cleaned)
        self.assertIn("class Solution {", cleaned)

    def test_the_reported_decoy(self):
        decoy = ("// class principale" + chr(10) +
                  "class Solution { static int F(int n) { return n; } }" + chr(10))
        cleaned = supervisor.cs_strip_comments(decoy)
        self.assertNotIn("principale", cleaned)
        # Et une methode COMMENTEE disparait du texte que lit le chemin direct.
        with_dead = cleaned + "// static int Morte(int n) { return 0; }" + chr(10)
        self.assertNotIn("Morte", supervisor.cs_strip_comments(with_dead))


class PackageJavaTest(unittest.TestCase):
    """Un `package ...;` colle depuis un IDE est reconnu sur la source BLANCHIE : la notation
    le rejette avec un diagnostic clair plutot que de donner 0 sur « aucune methode
    exploitable ». Un `package` en commentaire ou en chaine ne declenche rien."""

    def test_declaration_recognized(self):
        for src in ('package exo1;' + chr(10) + 'class Solution {}',
                    'package com.exo.tp1 ;' + chr(10) + 'class S {}'):
            self.assertTrue(supervisor.PACKAGE_JAVA.search(supervisor.blank_code(src)), src)

    def test_inert_package_does_not_trigger(self):
        for src in ('// package exo1;' + chr(10) + 'class Solution {}',
                    'class S { String p = ' + chr(34) + 'package x;' + chr(34) + '; }',
                    'class Solution { static int f(){ return 1; } }'):
            self.assertFalse(supervisor.PACKAGE_JAVA.search(supervisor.blank_code(src)), src)


class CoverageRustTest(unittest.TestCase):
    """Formes Rust LÉGITIMES qui valaient 0 (revue #246, 58e tour) : trait d'un module importé ou
    désigné par chemin, attribut sur la ligne de l'`impl`, `impl` sur la ligne de la structure,
    et méthode déclarée par deux traits (E0034)."""

    POINT = ("pub struct Point { x: i32, y: i32 }\n"
             "impl Point {\n    pub fn new(x: i32, y: i32) -> Self { Point { x, y } }\n}\n")

    def api(self, src):
        return {t: (c, m) for t, c, m in supervisor.rust_object_api(src)}

    def test_trait_declared_in_a_module_and_imported_by_use(self):
        src = ("mod formes {\n    pub trait Norme { fn norme(&self) -> i32; }\n}\n"
               "use formes::Norme;\n" + self.POINT +
               "impl Norme for Point {\n    fn norme(&self) -> i32 { self.x + self.y }\n}\n")
        self.assertEqual({"norme"}, {m[1] for m in self.api(src)["Point"][1]})
        self.assertEqual(["Norme"], supervisor.rust_implemented_traits(src))
        server = supervisor.rust_server_source([], src, supervisor.rust_object_api(src))
        self.assertIn("use crate::Norme as _;", server)

    def test_trait_named_by_a_path(self):
        src = ("mod formes {\n    pub trait Norme { fn norme(&self) -> i32;\n"
               "        fn double(&self) -> i32 { 2 * self.norme() } }\n}\n" + self.POINT +
               "impl formes::Norme for Point {\n    fn norme(&self) -> i32 { self.x + self.y }\n}\n")
        # Les méthodes par défaut du trait suivent aussi par le dernier segment du chemin.
        self.assertEqual({"norme", "double"}, {m[1] for m in self.api(src)["Point"][1]})
        self.assertEqual(["formes::Norme"], supervisor.rust_implemented_traits(src))
        server = supervisor.rust_server_source([], src, supervisor.rust_object_api(src))
        self.assertIn("use crate::formes::Norme as _;", server)
        # `crate::` et `self::` (au premier niveau) désignent la même racine.
        for prefix in ("crate::", "self::"):
            other = src.replace("impl formes::Norme", "impl %sformes::Norme" % prefix)
            self.assertEqual(["formes::Norme"], supervisor.rust_implemented_traits(other), prefix)
        # Un module amené par `use` (`use std::fmt;` puis `fmt::Display`) est joignable aussi ;
        # un chemin externe absolu ou un module inconnu ne sont pas importés.
        self.assertEqual(["fmt::Display"], supervisor.rust_implemented_traits(
            "use std::fmt;\nstruct P;\nimpl fmt::Display for P {\n}\n"))
        self.assertEqual([], supervisor.rust_implemented_traits(
            "struct P;\nimpl ::std::fmt::Display for P {\n}\nimpl ailleurs::T for P {\n}\n"))

    def test_trait_impl_inside_a_module_keeps_the_former_import(self):
        # `impl` d'un module pour un type réexporté : seul un trait de premier niveau nommé seul.
        src = ("pub trait Forme { fn aire(&self) -> i32; }\n"
               "mod geo {\n    use super::Forme;\n    pub struct C { pub c: i32 }\n"
               "    impl Forme for C { fn aire(&self) -> i32 { self.c } }\n"
               "    impl super::Forme2 for C { }\n}\npub use geo::C;\n")
        self.assertEqual(["Forme"], supervisor.rust_implemented_traits(src))

    def test_attribute_on_the_impl_line(self):
        for attrs in ("#[allow(dead_code)] ", "#[allow(dead_code)] #[allow(unused)] "):
            src = ("pub struct Point { x: i32, y: i32 }\n"
                   + attrs + "impl Point {\n    pub fn new(x: i32, y: i32) -> Self { Point { x, y } }\n"
                   "    pub fn somme(&self) -> i32 { self.x + self.y }\n}\n")
            self.assertEqual(([("new", ["i32", "i32"])], [("i32", "somme", [])]),
                             self.api(src)["Point"], attrs)
        # Le mot `impl` DANS l'attribut ne sert pas de repère de profondeur.
        nested = "mod m {\n    pub struct Q;\n    #[doc(impl)] impl Q { pub fn f(&self) -> i32 { 1 } }\n}\n"
        self.assertEqual([], supervisor.rust_impl_blocks(nested))

    def test_impl_on_the_line_of_the_struct(self):
        src = ("struct P { x: i32 } impl P { pub fn new(x: i32) -> Self { P { x } } "
               "pub fn double(&self) -> i32 { self.x * 2 } }\n")
        self.assertEqual(([("new", ["i32"])], [("i32", "double", [])]), self.api(src)["P"])
        # Après `;` aussi ; mais un `impl` imbriqué dans une fonction reste écarté.
        unit = "struct U; impl U { pub fn un(&self) -> i32 { 1 } }\n"
        self.assertEqual([("i32", "un", [])], self.api(unit)["U"][1])
        inner = "struct V;\nfn f() { struct W; impl W { fn g(&self) -> i32 { 1 } } }\n"
        self.assertEqual([], supervisor.rust_impl_blocks(inner))

    def test_method_declared_by_two_traits(self):
        src = ("pub trait A { fn m(&self) -> i32; }\npub trait B { fn m(&self) -> i32; }\n"
               + self.POINT.replace("\n}\n", "\n    pub fn somme(&self) -> i32 { self.x + self.y }\n}\n")
               + "impl A for Point { fn m(&self) -> i32 { self.x } }\n"
               "impl B for Point { fn m(&self) -> i32 { self.y } }\n")
        self.assertEqual([("Point", "m", ["A", "B"])], supervisor.rust_ambiguous_methods(src))
        # `m` n'est pas relayée (le serveur ne compilerait pas) ; le reste du type l'est.
        self.assertEqual([("i32", "somme", [])], self.api(src)["Point"][1])
        self.assertNotIn(".m(", supervisor.rust_server_source([], src, supervisor.rust_object_api(src)))
        # Harnais qui l'appelle : refus qui nomme la méthode et les traits.
        for harness in ("Point::new(1, 2).m() == 1", "<Point as A>::m(&Point::new(1, 2)) == 1"):
            with self.assertRaises(supervisor.SubmissionRefused) as refused:
                supervisor.check_rust_ambiguous_calls(src, harness)
            message = str(refused.exception)
            for word in ("`m`", "`Point`", "`A`", "`B`", "E0034"):
                self.assertIn(word, message)
        # Harnais qui ne l'appelle pas : noté normalement.
        supervisor.check_rust_ambiguous_calls(src, "Point::new(1, 2).somme() == 3")
        # Méthode par défaut des deux traits : ambiguë aussi.
        defaults = src.replace("fn m(&self) -> i32; }", "fn m(&self) -> i32 { 0 } }")
        defaults = defaults.replace(" fn m(&self) -> i32 { self.x } ", " ").replace(
            " fn m(&self) -> i32 { self.y } ", " ")
        self.assertEqual([("Point", "m", ["A", "B"])], supervisor.rust_ambiguous_methods(defaults))
        # Une méthode INHÉRENTE du même nom a la priorité en Rust : rien d'ambigu.
        inherent = src.replace("pub fn somme", "pub fn m(&self) -> i32 { 7 }\n    pub fn somme")
        self.assertEqual([], supervisor.rust_ambiguous_methods(inherent))
        self.assertIn("m", {m[1] for m in self.api(inherent)["Point"][1]})
        # Un seul trait : rien d'ambigu.
        self.assertEqual([], supervisor.rust_ambiguous_methods(self.POINT))

    def test_impl_pattern_stays_linear(self):
        # Ancre après `{};`, attributs et chemin bornés : pas de relecture quadratique.
        for chunk in (";#[a] impl a::b::c ", ";impl " + "a" * 50, "};impl<T> x::y<T> for "):
            begin = time.perf_counter()
            supervisor.rust_object_api(chunk * 10000)
            supervisor.rust_implemented_traits(chunk * 10000)
            self.assertLess(time.perf_counter() - begin, 10.0, chunk)


class CoverageRound59Test(unittest.TestCase):
    """Cinquante-neuvième tour de revue (#246) : Rust (trait d'un module, `From` répété), Go
    (pile sans constructeur) et C# (contrainte générique `where`)."""

    NORME = ("pub trait Norme { fn norme(&self) -> i32; }\n"
             "mod geo {\n    pub struct P { pub x: i32 }\n"
             "    impl P {\n        pub fn new(x: i32) -> Self { P { x } }\n"
             "        pub fn double(&self) -> i32 { self.x * 2 }\n    }\n"
             "    impl super::Norme for P { fn norme(&self) -> i32 { self.x } }\n}\n"
             "use geo::P;\n")

    def methods(self, src):
        return {t: {m[1] for m in ms} for t, _, ms in supervisor.rust_object_api(src)}

    def test_rust_super_trait_in_a_module_is_imported(self):
        # Régression : relayée sans être importée, `norme` faisait refuser tout le serveur
        # (E0599), même pour `P::new(3).double() == 6`.
        self.assertEqual(["Norme"], supervisor.rust_implemented_traits(self.NORME))
        self.assertEqual({"P": {"double", "norme"}}, self.methods(self.NORME))
        server = supervisor.rust_server_source([], self.NORME, supervisor.rust_object_api(self.NORME))
        self.assertIn("use crate::Norme as _;", server)

    def test_rust_self_and_super_paths_resolved_from_the_module(self):
        src = self.NORME.replace(
            "}\nuse geo::P;",
            "    pub trait Local { fn loc(&self) -> i32; }\n"
            "    impl self::Local for P { fn loc(&self) -> i32 { 1 } }\n"
            "    pub mod outils {\n        pub trait Outil { fn outil(&self) -> i32; }\n    }\n"
            "    impl self::outils::Outil for P { fn outil(&self) -> i32 { 2 } }\n"
            "}\nmod m {\n    pub trait T { fn t(&self) -> i32; }\n}\nuse geo::P;")
        src = src.replace("impl super::Norme for P { fn norme(&self) -> i32 { self.x } }",
                          "impl super::Norme for P { fn norme(&self) -> i32 { self.x } }\n"
                          "    impl super::m::T for P { fn t(&self) -> i32 { 3 } }")
        self.assertEqual(["Norme", "geo::Local", "geo::outils::Outil", "m::T"],
                         supervisor.rust_implemented_traits(src))
        self.assertEqual({"P": {"double", "norme", "loc", "outil", "t"}}, self.methods(src))
        server = supervisor.rust_server_source([], src, supervisor.rust_object_api(src))
        for path in ("Norme", "geo::Local", "geo::outils::Outil", "m::T"):
            self.assertIn("use crate::%s as _;" % path, server)

    def test_rust_trait_not_importable_is_not_relayed(self):
        # Trait PRIVÉ du module, module intermédiaire privé, `super::` qui ne se résout pas :
        # pas d'import possible depuis le serveur, donc pas de relais (E0599 sinon) ; les
        # méthodes inhérentes restent relayées.
        src = self.NORME.replace(
            "}\nuse geo::P;",
            "    trait Prive { fn prive(&self) -> i32; }\n"
            "    impl self::Prive for P { fn prive(&self) -> i32 { 1 } }\n"
            "    mod cache {\n        pub trait C { fn cache(&self) -> i32; }\n    }\n"
            "    impl self::cache::C for P { fn cache(&self) -> i32 { 2 } }\n"
            "    impl super::Absent for P { fn absent(&self) -> i32 { 3 } }\n"
            "}\nuse geo::P;")
        self.assertEqual(["Norme"], supervisor.rust_implemented_traits(src))
        self.assertEqual({"P": {"double", "norme"}}, self.methods(src))
        # Un trait étranger nommé seul (prélude) reste relayé sans import, comme avant.
        prelude = ("pub struct Q { x: i32 }\nimpl Default for Q { fn default() -> Self { Q { x: 0 } } }\n"
                   "impl Q { pub fn x(&self) -> i32 { self.x } }\n")
        self.assertEqual([], supervisor.rust_implemented_traits(prelude))
        self.assertEqual([("Q", [("default", [])], [("i32", "x", [])])],
                         supervisor.rust_object_api(prelude))

    def test_rust_module_paths_stay_linear(self):
        for chunk in ("mod a { impl self::T for P { } ", "mod a { trait T { } } ",
                      "mod a { impl super::super::T for P {} } "):
            begin = time.perf_counter()
            supervisor.rust_object_api(chunk * 5000)
            supervisor.rust_implemented_traits(chunk * 5000)
            self.assertLess(time.perf_counter() - begin, 10.0, chunk)

    def test_rust_nested_modules_stay_linear(self):
        # Revue #246 : `RUST_MOD` est ancré en début de ligne, donc l'imbrication se provoque
        # avec un `mod` par ligne. 14 000 modules imbriqués coûtaient 17 s et 800 Mo par cas.
        def analyse(src):
            supervisor.rust_object_api(src)
            supervisor.rust_implemented_traits(src)
        def prepare(n):
            return ("pub fn f(a: i32) -> i32 { a }\n"
                    + "pub mod a{\npub trait T { fn t(&self); }\nimpl T for u8 { fn t(&self) {} }\n" * n,)
        self.assertLess(growth_ratio(analyse, prepare, 500, 8000), 3.0)
        tracemalloc.start()
        try:
            analyse(*prepare(2000))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 60_000_000)

    def test_rust_module_path_is_bounded(self):
        # Au-delà de la borne, le chemin vaut None : le trait n'est pas importable, donc ses
        # méthodes ne sont pas relayées (le serveur compile) ; en deçà, il est résolu.
        def path_of_trait(depth):
            src = "pub mod m {\n" * depth + "pub trait N { fn n(&self); }\n" + "}\n" * depth
            depths, _ = supervisor._closings(src)
            pos = src.index("N {")
            return supervisor._rust_module_paths(src, depths, [pos])[pos]
        bound = supervisor.MAX_RUST_MODULE_DEPTH
        self.assertEqual(("m",) * bound, path_of_trait(bound))
        self.assertIsNone(path_of_trait(bound + 1))

    FROM = ("pub struct P { x: i32 }\n"
            "impl P {\n    pub fn new(x: i32) -> Self { P { x } }\n"
            "    pub fn get(&self) -> i32 { self.x }\n}\n"
            "impl From<i32> for P { fn from(x: i32) -> Self { P { x } } }\n"
            "impl From<f64> for P { fn from(x: f64) -> Self { P { x: x as i32 } } }\n")

    def test_rust_same_generic_trait_twice_is_not_ambiguous(self):
        # `From<i32>` et `From<f64>` : un seul trait, pas une ambiguïté E0034 entre traits.
        self.assertEqual([], supervisor.rust_ambiguous_methods(self.FROM))
        # `P::from(x)` ne se relaie pas sans annotation : écartée, sans refus.
        self.assertEqual([("P", [("new", ["i32"])], [("i32", "get", [])])],
                         supervisor.rust_object_api(self.FROM))
        supervisor.check_rust_ambiguous_calls(
            self.FROM, 'String::from("a").len() as i32 == P::new(1).get()')
        # Une fois seul, `From` reste un constructeur relayé, comme avant.
        once = self.FROM.replace(
            "impl From<f64> for P { fn from(x: f64) -> Self { P { x: x as i32 } } }\n", "")
        self.assertEqual([("from", ["i32"]), ("new", ["i32"])],
                         sorted(supervisor.rust_object_api(once)[0][1]))

    def test_rust_ambiguous_call_searched_in_the_blanked_harness_on_the_type(self):
        src = ("pub trait A { fn m(&self) -> i32; }\npub trait B { fn m(&self) -> i32; }\n"
               "pub struct P { x: i32 }\nimpl P { pub fn new(x: i32) -> Self { P { x } }\n"
               "    pub fn s(&self) -> i32 { self.x } }\n"
               "impl A for P { fn m(&self) -> i32 { 1 } }\nimpl B for P { fn m(&self) -> i32 { 2 } }\n")
        # Dans une chaîne, un commentaire, ou sur un AUTRE type : pas un appel de `P::m`.
        for harness in ('let t = ".m()"; P::new(1).s() == 1', "// p.m()\nP::new(1).s() == 1",
                        "Autre::m(3) == 1 && P::new(1).s() == 1"):
            supervisor.check_rust_ambiguous_calls(src, harness)
        for harness in ("P::new(1).m() == 1", "P::m(&P::new(1)) == 1", "A::m(&P::new(1)) == 1",
                        "<P as B>::m(&P::new(1)) == 2"):
            with self.assertRaises(supervisor.SubmissionRefused, msg=harness):
                supervisor.check_rust_ambiguous_calls(src, harness)
        # Deux traits distincts, dont l'un implémenté deux fois : ambigu, traits nommés une fois.
        twice = src.replace("pub trait B { fn m(&self) -> i32; }",
                            "pub trait B<T> { fn m(&self) -> i32; }").replace(
            "impl B for P { fn m(&self) -> i32 { 2 } }",
            "impl B<i32> for P { fn m(&self) -> i32 { 2 } }\nimpl B<f64> for P { fn m(&self) -> i32 { 3 } }")
        self.assertEqual([("P", "m", ["A", "B"])], supervisor.rust_ambiguous_methods(twice))

    PILE = ("package main\n\ntype Pile struct {\n    elems []int\n}\n\n"
            "func (p *Pile) Empiler(x int) { p.elems = append(p.elems, x) }\n\n"
            "func (p Pile) Taille() int { return len(p.elems) }\n")


class IncompleteGradingTest(unittest.TestCase):
    """Une PANNE ne doit jamais devenir une note ; une panne PROVOQUEE ne doit jamais devenir un
    reessai. grading_incomplete tranche entre les deux, et ces quatre cas la verrouillent."""

    def _o(self, **kw):
        return supervisor.CaseOutcome(False, **kw)

    def test_internal_error_makes_grading_incomplete(self):
        # Notre code a leve : jamais la faute de l'etudiant, meme s'il a aussi depasse un delai.
        self.assertTrue(supervisor.grading_incomplete([
            self._o(skipped=True, cause="erreur"),
            self._o(ran=True, timed_out=True)]))

    def test_exhausted_budget_stays_partial_grade(self):
        # Une solution correcte mais LENTE, sous le delai de chaque cas, epuise le budget de facon
        # reproductible : dans le conteneur, l'attente d'une place a deja eu lieu, le budget ne
        # mesure que le travail. En faire un 502 rendait la question impossible a noter (502 a
        # chaque renvoi) et bloquait une place a chaque essai : c'est une note PARTIELLE.
        self.assertFalse(supervisor.grading_incomplete([
            supervisor.CaseOutcome(True, ran=True),
            self._o(skipped=True, cause="budget")]))

    def test_budget_exhausted_by_student_stays_a_grade(self):
        # LE garde-fou anti-reessai : si un cas a atteint son delai, c'est l'etudiant qui a
        # consomme le budget — le rendre « incomplet » lui offrirait une tentative de plus
        # chaque fois qu'il fait tourner son code jusqu'au delai.
        self.assertFalse(supervisor.grading_incomplete([
            self._o(ran=True, timed_out=True),
            self._o(skipped=True, cause="budget")]))

    def test_full_disk_stays_a_grade(self):
        # C'est le code soumis qui ecrit : la cause est imputable, quel que soit le reste.
        self.assertFalse(supervisor.grading_incomplete([
            supervisor.CaseOutcome(True, ran=True),
            self._o(skipped=True, cause="espace")]))
        # Et une notation ordinaire n'est evidemment pas incomplete.
        self.assertFalse(supervisor.grading_incomplete([
            supervisor.CaseOutcome(True, ran=True), self._o(ran=True)]))


class CoverageCppJavaTest(unittest.TestCase):
    """Formes légitimes C++ et Java non couvertes (revue #246, 58e tour) : retour déduit (refus
    nommé), `using` d'un espace de noms, deuxième base, retour en fin de signature dans une
    classe, statique héritée appelée par la sous-classe Java."""

    NL = chr(10)


    # 5. Java : statique héritée appelée par la sous-classe.
    def test_java_statics_inherited_from_superclasses(self):
        own = {"Base": [("int", "util", ["int"])], "Mid": [("int", "deux", [])],
               "D": [("int", "deux", [])], "I": [("int", "interf", [])]}
        result = supervisor.java_inherited_statics(
            own, {"Base": None, "Mid": "Base", "D": "Mid", "I": None})
        self.assertEqual(result["D"], [("int", "deux", []), ("int", "util", ["int"])])
        self.assertEqual(result["Base"], [("int", "util", ["int"])])
        # Cycle (impossible en Java compilé) : arrêt au premier nom déjà vu.
        self.assertEqual(supervisor.java_inherited_statics(
            {"X": [], "Y": [("int", "y", [])]}, {"X": "Y", "Y": "X"})["X"], [("int", "y", [])])

    def test_java_inherited_statics_are_bounded(self):
        chain = {"C%d" % i: [("int", "f%d" % i, [])] for i in range(supervisor.MAX_ANCESTORS + 2)}
        supers = {"C%d" % i: "C%d" % (i + 1) for i in range(supervisor.MAX_ANCESTORS + 1)}
        with self.assertRaises(supervisor.SubmissionRefused):
            supervisor.java_inherited_statics(chain, supers)


class CoverageCppRound59Test(unittest.TestCase):
    """Héritage C++ (revue #246, 59e tour) : `using Base::nom;` en héritage multiple, losanges
    virtuels et non virtuels, et coût des bases répétées et des espaces de noms imbriqués."""

    NL = chr(10)


class CoverageCppRound60Test(unittest.TestCase):
    """Héritage C++ (revue #246, 60e tour) : coût de la recherche de nom à bases virtuelles
    nombreuses, budget et profondeur des `using Base::nom;`, base désignée par un nom qualifié."""

    NL = chr(10)


    @staticmethod
    def _virtual_fan(virtuals, classes=1, roots=60):
        # Z0..Z59 ; O0..O7 : Z0..Z59 avec f ; V0..Vn : O0..O7 ; P avec f ; Yk : P, virtual V…
        # avec g. C++ valide : `f` est ambigu sur Yk (P::f et les Oi::f), `g` seul est relayé.
        zs = ", ".join("Z%d" % z for z in range(roots))
        os_ = ", ".join("O%d" % o for o in range(8))
        parts = ["struct Z%d {};" % z for z in range(roots)]
        parts += ["struct O%d : %s { int f(); };" % (o, zs) for o in range(8)]
        parts += ["class V%d : %s { };" % (v, os_) for v in range(virtuals)]
        parts.append("struct P { int f(); };")
        vs = ", ".join("virtual V%d" % v for v in range(virtuals))
        parts += ["struct Y%d : P, %s { int g(); };" % (y, vs) for y in range(classes)]
        return chr(10).join(parts) + chr(10)


class CoverageCppRound62Test(unittest.TestCase):
    """Revue #246, 62e tour (C++) : borne STRUCTURELLE de la hiérarchie vérifiée une fois avant
    toute recherche de nom (au lieu de budgets comptés au fil de l'eau), base désignée ambiguë,
    classe imbriquée homonyme d'une base."""

    NL = chr(10)


    @staticmethod
    def _dense(methods, levels, width, virtual=False):
        # `struct T` à `methods` méthodes ; `levels` niveaux de `width` classes, chacune à bases
        # (privées) T et tout le niveau précédent ; X sur le dernier niveau ; `struct D : T, X`.
        v = "virtual " if virtual else ""
        lines = ["struct T {"] + ["int f%d();" % i for i in range(methods)] + ["};"]
        prev = []
        for level in range(levels):
            cur = ["L%dW%d" % (level, w) for w in range(width)]
            lines += ["class %s : %s {};" % (c, ", ".join(v + b for b in ["T"] + prev)) for c in cur]
            prev = cur
        lines.append("class X : %s {};" % ", ".join(v + b for b in prev))
        lines.append("struct D : %sT, X { int z(); };" % v)
        return chr(10).join(lines + [""])

    @staticmethod
    def _roots_pairs(names):
        # D : P0..P15 ; Pa : G0..G3 (privées) ; Gi : B0..B7 ; Bk : 16 racines R. Chaque nom est
        # déclaré par un Pa et par une racine : jusqu'à 2 048 jeux de déclarants distincts, chacun
        # parcourant la hiérarchie au-dessus de sa racine (240 liens de base).
        roots, ps = ["R%d" % j for j in range(128)], ["P%d" % a for a in range(16)]
        dp, dr = {p: [] for p in ps}, {r: [] for r in roots}
        for i in range(names):
            k = i % 2048
            dp[ps[k % 16]].append("int g%d();" % i)
            dr[roots[k // 16]].append("int g%d();" % i)
        lines = ["struct %s{%s};" % (r, "".join(dr[r])) for r in roots]
        lines += ["struct B%d:%s{};" % (b, ",".join(roots[16 * b:16 * b + 16])) for b in range(8)]
        lines += ["class G%d:%s{};" % (x, ",".join("B%d" % b for b in range(8))) for x in range(4)]
        lines += ["struct %s:%s{%s};" % (q, ",".join("G%d" % x for x in range(4)), "".join(dp[q]))
                  for q in ps]
        lines.append("struct D:%s{int z();};" % ",".join(ps))
        return chr(10).join(lines + [""])


    @staticmethod
    def _distinct_triples(names):
        # Revue #246 (63e tour) : sous les bornes structurelles, chaque nom est déclaré par un
        # Ua et deux racines distinctes — un JEU de déclarants différent par nom.
        letters = string.ascii_letters
        def ident(i):
            out, i = "", i + 52
            while i:
                out, i = letters[i % 52] + out, i // 52
            return out
        roots = ["R%d" % i for i in range(61)]
        pubs = ["U%d" % i for i in range(15)]
        decl = {c: [] for c in roots + pubs}
        combos = itertools.product(range(15), itertools.combinations(range(61), 2))
        for i, (a, rs) in zip(range(names), combos):
            decl[pubs[a]].append("int %s();" % ident(i))
            for r in rs:
                decl[roots[r]].append("int %s();" % ident(i))
        parts = ["struct %s{%s};\n" % (c, "".join(decl[c])) for c in roots + pubs]
        parts.append("class M1:%s{};\n" % ",".join("virtual " + r for r in roots[:16]))
        for m in range(2, 5):
            bases = ["M%d" % (m - 1)] + roots[16 + 15 * (m - 2):31 + 15 * (m - 2)]
            parts.append("class M%d:%s{};\n" % (m, ",".join("virtual " + b for b in bases)))
        chain = ["M4"]
        for c in range(58):
            parts.append("class C%d:%s{};\n" % (c, ",".join("virtual " + b for b in chain[-3:])))
            chain.append("C%d" % c)
        parts.append("struct D:%s{int z();};\n" % ",".join(pubs + [chain[-1]]))
        return "".join(parts)


    @staticmethod
    def _chain(prefix, count):
        # `count` classes à base, en chaîne : X0, X1 : X0, …
        return "struct %s0 { int a() { return 1; } };\n" % prefix + "".join(
            "struct %s%d : %s%d {};\n" % (prefix, i, prefix, i - 1) for i in range(1, count + 1))


class Review24Test(unittest.TestCase):
    """Champs lus sur la source nettoyee, `pub` Rust, import serveur aliase, classe Java de
    premier niveau, zombies. Chaque test garde aussi la forme qui marchait deja."""

    NL, TAB, BT, Q = chr(10), chr(9), chr(96), chr(34)

    def test_rust_field_comment_loses_nothing(self):
        # PRECONDITION seulement : la capture fonctionne sur la source NETTOYEE. Le defaut etait
        # a l'APPEL (run_rust_rpc lui passait la source brute), invisible ici : il est garde par
        # rust_commented_field_graded_correctly dans RpcGradingIntegrationTest.
        src = self.NL.join(["struct Rectangle {",
                            "    largeur: i32, // en cm, environ",
                            "    hauteur: i32,",
                            "}", ""])
        field_list = supervisor.rust_capture_fields(supervisor.blank_code(src, rust=True))
        self.assertEqual(field_list.get("Rectangle"), [("largeur", "i32"), ("hauteur", "i32")])

    def test_rust_pub_fields(self):
        src = self.NL.join(["pub struct Rectangle {",
                            "    pub largeur: i32,",
                            "    pub(crate) hauteur: i32,",
                            "}", ""])
        self.assertEqual(supervisor.rust_struct_fields(src).get("Rectangle"),
                         [("largeur", "i32"), ("hauteur", "i32")])
        # La forme sans visibilite marche toujours.
        bare = self.NL.join(["struct Rectangle {", "    largeur: i32,", "    hauteur: i32,",
                           "}", ""])
        self.assertEqual(supervisor.rust_struct_fields(bare).get("Rectangle"),
                         [("largeur", "i32"), ("hauteur", "i32")])


    def test_rust_server_import_aliased(self):
        server = supervisor.rust_server_source(
            [("i32", "doubler", ["i32"])], "fn doubler(n: i32) -> i32 { n * 2 }")
        self.assertIn("Write as MooditWrite", server)
        self.assertNotIn("use std::io::{BufRead, Write};", server)


    def test_zombie_with_live_threads_is_a_survivor(self):
        # Le fil PRINCIPAL sorti affiche le processus en Z alors que ses autres fils tournent :
        # le juger mort le laissait survivre au cas suivant (regression de la 24e passe).
        self.assertTrue(supervisor.tasks_alive(["Z", "S"]))
        self.assertTrue(supervisor.tasks_alive(["R"]))
        # Mort pour de bon : rien a tuer, seulement a recolter.
        self.assertFalse(supervisor.tasks_alive(["Z"]))
        self.assertFalse(supervisor.tasks_alive(["Z", "X"]))
        status_text = self.NL.join(["Name:" + self.TAB + "x", "State:" + self.TAB + "Z (zombie)",
                               "Uid:" + self.TAB + "1300" + self.TAB + "1300", ""])
        self.assertEqual(supervisor.real_uid(status_text), "1300")
        self.assertIsNone(supervisor.real_uid("Name:" + self.TAB + "x"))
        # Le nom du programme peut contenir « ) S » : on lit apres la DERNIERE parenthese.
        self.assertEqual(supervisor.task_state("42 (a) S (b) R 1 2 3"), "R")


class Review25Test(unittest.TestCase):
    """Lecteurs de parametres uniques (C, C#), alias C#, qualificatifs C, cause d'une exception,
    liens jamais suivis."""

    NL = chr(10)


    def test_environment_error_is_not_a_bug(self):
        # OSError (disque, lien, processus) : l'etudiant peut la provoquer -> une note, pas un
        # 502 qui lui offrirait un reessai.
        self.assertEqual(supervisor.exception_cause(OSError(28, "No space left")), "environnement")
        self.assertEqual(supervisor.exception_cause(PermissionError()), "environnement")
        # Bogue de logique du superviseur : seul cas non imputable.
        self.assertEqual(supervisor.exception_cause(KeyError("x")), "erreur")
        self.assertFalse(supervisor.grading_incomplete(
            [supervisor.CaseOutcome(False, skipped=True, cause="environnement")]))

    @unittest.skipUnless(os.name == "posix", "liens symboliques POSIX ; couvert en CI (Linux)")
    def test_root_never_follows_a_link(self):
        # `/box/cargo -> /` : root suivait le lien et verrouillait la cible entiere. Une racine
        # qui est un lien est ignoree, sans meme tenter de la changer.
        with tempfile.TemporaryDirectory() as d:
            target_file = os.path.join(d, "cible")
            os.makedirs(target_file)
            file_path = os.path.join(target_file, "f")
            with open(file_path, "w") as f:
                f.write("x")
            os.chmod(file_path, 0o644)
            link = os.path.join(d, "lien")
            os.symlink(target_file, link)
            supervisor.lock_sources(link)
            self.assertEqual(os.stat(file_path).st_mode & 0o777, 0o644)
            # chown_tree : un chown vers son propre UID ne laisse aucune trace, on relève donc les
            # appels. Ni la cible ni rien dessous ne doit être visé (root y donnait la cible —
            # `/` pour un lien posé par l'étudiant — à l'étudiant).
            with unittest.mock.patch.object(supervisor.os, "chown") as chown:
                supervisor.chown_tree(link, 4242, 4242)
            self.assertEqual([], chown.call_args_list)


class Review26Test(unittest.TestCase):
    """Correctifs qu'aucun test ne faisait rougir (trouves par mutation) : priorite des canaris
    sur « incomplet », noteur tue non concluant."""

    def _err(self):
        return supervisor.CaseOutcome(False, skipped=True, cause="erreur")

    def test_forgery_never_becomes_a_retry(self):
        self.assertFalse(supervisor.job_incomplete("incoherents", [self._err()]))
        # Sans falsification, l'erreur de logique rend bien le job incomplet...
        self.assertTrue(supervisor.job_incomplete("ok", [self._err()]))
        # ...et un job ordinaire ne l'est pas.
        self.assertFalse(supervisor.job_incomplete("ok", [supervisor.CaseOutcome(True, ran=True)]))

    def test_grader_killed_by_signal_is_inconclusive(self):
        self.assertTrue(supervisor.grader_killed(-9, False))
        # Un verdict obtenu, une sortie normale, ou pas de code : pas « tue ».
        self.assertFalse(supervisor.grader_killed(-9, True))
        self.assertFalse(supervisor.grader_killed(0, False))
        self.assertFalse(supervisor.grader_killed(1, False))
        self.assertFalse(supervisor.grader_killed(None, False))

    def test_grader_exit_zero_without_token_is_lost_output(self):
        # Les noteurs ne rendent 0 qu'apres avoir ecrit le jeton : 0 sans jeton = ecriture
        # perdue chez le noteur (grader.err sur son tmpfs plein), pas un harnais qui renvoie
        # faux. Ce tmpfs n'est ecrit que par root et le noteur : panne de PLATEFORME
        # (grader_lost, evenement noteur_sature), jamais imputee a l'etudiant (lost).
        self.assertTrue(supervisor.grader_output_lost(0, False))
        self.assertFalse(supervisor.grader_output_lost(0, True))      # jeton recu
        self.assertFalse(supervisor.grader_output_lost(1, False))     # harnais faux
        self.assertFalse(supervisor.grader_output_lost(-9, False))    # tue : grader_killed
        self.assertFalse(supervisor.grader_output_lost(None, False))  # lancement impossible
        saved_state, saved_events = supervisor.EXIT_STATE, list(supervisor.EVENTS)
        try:
            supervisor.EXIT_STATE = supervisor.ExitState(3)
            supervisor.note_grader_output_lost(1, False)
            self.assertFalse(supervisor.EXIT_STATE.lost)
            self.assertFalse(supervisor.EXIT_STATE.grader_lost)
            supervisor.note_grader_output_lost(0, False)
            self.assertFalse(supervisor.EXIT_STATE.lost)
            self.assertTrue(supervisor.EXIT_STATE.grader_lost)
            self.assertEqual(supervisor.EVENTS[-1]["type"], "noteur_sature")
            self.assertEqual(supervisor.EVENTS[-1]["case"], 3)
            # grader.err arrive a la rlimit du noteur : c'est le HARNAIS qui a trop ecrit
            # (EFBIG), pas une saturation du tmpfs — sortie perdue, comme avant.
            supervisor.EXIT_STATE = supervisor.ExitState(4)
            with tempfile.TemporaryDirectory() as d:
                err_path = os.path.join(d, "grader.err")
                with open(err_path, "wb") as f:
                    f.truncate(supervisor.FSIZE_LIMIT)
                supervisor.note_grader_output_lost(0, False, err_path)
                self.assertTrue(supervisor.EXIT_STATE.lost)
                self.assertTrue(supervisor.EXIT_STATE.grader_err_capped)
                self.assertFalse(supervisor.EXIT_STATE.grader_lost)
                self.assertEqual(supervisor.EVENTS[-1]["type"], "espace_sature")
                self.assertEqual(supervisor.EVENTS[-1]["case"], 4)
                # Au plafond, QUEL QUE SOIT le code de sortie : `eprintln!` panique en Rust et
                # `Console.Error.WriteLine` lève en C# sur EFBIG — le noteur sort en 1, pas en 0.
                for code in (1, 3, -9, None):
                    supervisor.EXIT_STATE = supervisor.ExitState(7)
                    events = len(supervisor.EVENTS)
                    supervisor.note_grader_output_lost(code, False, err_path)
                    self.assertTrue(supervisor.EXIT_STATE.lost, code)
                    self.assertTrue(supervisor.EXIT_STATE.grader_err_capped, code)
                    self.assertFalse(supervisor.EXIT_STATE.grader_lost, code)
                    self.assertEqual(events + 1, len(supervisor.EVENTS))
                    self.assertEqual(supervisor.EVENTS[-1]["type"], "espace_sature")
                # Jeton reçu (fail-closed : seul un cas sans jeton est touché), même au plafond.
                for code in (0, 1):
                    supervisor.EXIT_STATE = supervisor.ExitState(8)
                    events = len(supervisor.EVENTS)
                    supervisor.note_grader_output_lost(code, True, err_path)
                    self.assertFalse(supervisor.EXIT_STATE.lost, code)
                    self.assertFalse(supervisor.EXIT_STATE.grader_err_capped, code)
                    self.assertFalse(supervisor.EXIT_STATE.grader_lost, code)
                    self.assertEqual(events, len(supervisor.EVENTS))
                # Sortie 1 SOUS le plafond : un harnais qui renvoie faux, rien à poser.
                supervisor.EXIT_STATE = supervisor.ExitState(9)
                events = len(supervisor.EVENTS)
                with open(err_path, "wb") as f:
                    f.truncate(supervisor.FSIZE_LIMIT - 1)
                supervisor.note_grader_output_lost(1, False, err_path)
                self.assertFalse(supervisor.EXIT_STATE.lost)
                self.assertFalse(supervisor.EXIT_STATE.grader_err_capped)
                self.assertFalse(supervisor.EXIT_STATE.grader_lost)
                self.assertEqual(events, len(supervisor.EVENTS))
                # Un octet sous le plafond : saturation du tmpfs du noteur.
                supervisor.EXIT_STATE = supervisor.ExitState(5)
                with open(err_path, "wb") as f:
                    f.truncate(supervisor.FSIZE_LIMIT - 1)
                supervisor.note_grader_output_lost(0, False, err_path)
                self.assertFalse(supervisor.EXIT_STATE.lost)
                self.assertTrue(supervisor.EXIT_STATE.grader_lost)
            # grader.err absent (illisible) : saturation du tmpfs du noteur.
            supervisor.EXIT_STATE = supervisor.ExitState(6)
            supervisor.note_grader_output_lost(0, False, os.path.join("absent", "grader.err"))
            self.assertTrue(supervisor.EXIT_STATE.grader_lost)
        finally:
            supervisor.EXIT_STATE = saved_state
            supervisor.EVENTS[:] = saved_events


class Review27Test(unittest.TestCase):
    """root ne suit aucun lien ; le noteur nait prive ; l'analyse des sources est lineaire."""

    @unittest.skipUnless(os.name == "posix", "POSIX ; couvert en CI (Linux)")
    def test_permissions_do_not_follow_a_link(self):
        with tempfile.TemporaryDirectory() as d:
            target_file = os.path.join(d, "cible")
            with open(target_file, "w") as f:
                f.write("x")
            os.chmod(target_file, 0o644)
            link = os.path.join(d, "lien")
            os.symlink(target_file, link)
            with self.assertRaises(OSError):
                supervisor.set_owner_mode(link, os.getuid(), os.getgid(), 0o600)
            self.assertEqual(os.stat(target_file).st_mode & 0o777, 0o644)
            # Un fichier ordinaire, lui, recoit bien ses droits.
            supervisor.set_owner_mode(target_file, os.getuid(), os.getgid(), 0o600)
            self.assertEqual(os.stat(target_file).st_mode & 0o777, 0o600)
            # Arbre : le lien est ignore, le reste est change.
            os.chmod(target_file, 0o644)
            subdir = os.path.join(d, "arbre")
            os.makedirs(subdir)
            os.symlink(target_file, os.path.join(subdir, "l"))
            with open(os.path.join(subdir, "f"), "w") as f:
                f.write("y")
            supervisor.set_owner_mode_tree(subdir, os.getuid(), os.getgid(), 0o600, 0o700)
            self.assertEqual(os.stat(target_file).st_mode & 0o777, 0o644)
            self.assertEqual(os.stat(os.path.join(subdir, "f")).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(subdir).st_mode & 0o777, 0o700)

    @unittest.skipUnless(os.name == "posix", "POSIX ; couvert en CI (Linux)")
    def test_reread_follows_neither_link_nor_fifo(self):
        with tempfile.TemporaryDirectory() as d:
            secret = os.path.join(d, "secret")
            with open(secret, "w") as f:
                f.write("contenu")
            link = os.path.join(d, "run.out")
            os.symlink(secret, link)
            self.assertEqual(supervisor.read_capped(link), "")
            fifo = os.path.join(d, "fifo")
            os.mkfifo(fifo)
            # Sans O_NONBLOCK, cette lecture bloquait jusqu'au mur du conteneur.
            self.assertEqual(supervisor.read_capped(fifo), "")
            # Et une FIFO garnie n'est pas relue non plus : seul un fichier ORDINAIRE l'est.
            pipe_end = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
            try:
                os.write(pipe_end, b"donnees")
                self.assertEqual(supervisor.read_capped(fifo), "")
            finally:
                os.close(pipe_end)
            self.assertEqual(supervisor.read_capped(secret), "contenu")

    @unittest.skipUnless(os.name == "posix", "POSIX ; couvert en CI (Linux)")
    def test_root_compiler_creates_private_files(self):
        r = subprocess.run(["sh", "-c", "umask"], capture_output=True, text=True,
                           preexec_fn=supervisor.preexec_compile)
        self.assertEqual(r.stdout.strip(), "0077")

    def test_control_char_output_stays_bounded_once_escaped(self):
        cap = supervisor.EXEC_OUTPUT_CAP
        full_output = chr(1) * cap + "VERDICT"
        bounded = supervisor.bound_json(full_output)
        self.assertLessEqual(len(json.dumps(bounded, ensure_ascii=False)), supervisor.EXEC_JSON_CAP)
        self.assertTrue(bounded.endswith("VERDICT"))      # la queue, qui porte le verdict, reste
        # Le PIRE texte ordinaire au plafond de read_capped (que des sauts de ligne et des
        # guillemets, deux octets chacun une fois echappes) passe INTACT : un dump SQL en depend.
        worst = (chr(10) + chr(34)) * (cap // 2)
        self.assertEqual(supervisor.bound_json(worst), worst)

    def test_source_analysis_is_linear(self):
        # Une tete en \s* multiligne, ou des parametres jamais fermes, faisaient repartir le
        # moteur de chaque ligne jusqu'au bout : 100 000 caracteres prenaient des minutes, a
        # chaque cas, hors de tout delai de compilation. Lineaire, chaque motif repond en
        # millisecondes ; le seuil laisse une marge large a une machine de CI lente.
        n = 200_000
        inputs = ["\t\n" * (n // 2), "\n" * n, " " * n, "static " * (n // 7),
                   "int a(" * (n // 6), "fn a(" * (n // 5), "{static int a(" * (n // 14),
                   "\n  static int a(" * (n // 16), "struct a {" * (n // 10),
                   "class a " * (n // 8), "package a" * (n // 9), "impl a " * (n // 7),
                   # Une ancre ^ par LIGNE : sur une seule ligne, aucun motif ancre ne repart.
                   "\nint a(" * (n // 7), "\nfn a(" * (n // 6), "\nstruct a {" * (n // 11),
                   # Revue #246 : ouvertures jamais fermees (template C++, groupe Go, espace
                   # de noms, constructeur C#).
                   "template<" * (n // 9), "\nvar (" * (n // 6), "namespace a " * (n // 12),
                   "\na(" * (n // 3),
                   # Qualificatif repete UN PAR LIGNE : son `\s+` franchit la fin de ligne, et
                   # un groupe non borne repartait de chaque ligne (C_FUNC, RUST_MAIN) ; corps
                   # de structure Go jamais ferme (GO_STRUCT_BODY).
                   "static\n" * (n // 7), "const\n" * (n // 6), "inline\n" * (n // 7),
                   "async\n" * (n // 6), "unsafe\n" * (n // 7),
                   "const\nasync\nunsafe\n" * (n // 19), "type A struct{\n" * (n // 15),
                   # Revue #246 (4e passe) : restriction de visibilite et attribut Rust jamais
                   # fermes, repetes sur UNE ligne apres un `;` (RUST_FN, RUST_MAIN).
                   ";pub(" * (n // 5), ";#[" * (n // 3), ";pub (" * (n // 6),
                   ";#[a]" * (n // 5)]
        patterns = [(ident, m) for ident, m in vars(supervisor).items() if isinstance(m, re.Pattern)]
        slow = []
        for ident, pattern in patterns:
            for src_text in inputs:
                begin = time.perf_counter()
                for _ in pattern.finditer(src_text):
                    pass
                if time.perf_counter() - begin > 1.0:
                    slow.append(ident)
                    break
        self.assertEqual(slow, [])


class Review28Test(unittest.TestCase):
    """Reponses justes notees 0 en C#, Rust et C/C++ ; analyse lineaire."""

    NL = chr(10)

    def test_rust_constructor_returning_self(self):
        src = self.NL.join(["pub struct Rect { l: i64, h: i64 }",
                            "impl Rect {",
                            "    pub fn new(l: i64, h: i64) -> Self { Rect { l, h } }",
                            "    pub fn aire(&self) -> i64 { self.l * self.h }",
                            "}", ""])
        (typ, ctors, method_list), = supervisor.rust_object_api(src)
        self.assertEqual(ctors, [("new", ["i64", "i64"])])
        # La forme `-> Rect` marche toujours.
        (_, ctors2, _), = supervisor.rust_object_api(src.replace("-> Self", "-> Rect"))
        self.assertEqual(ctors2, [("new", ["i64", "i64"])])


    def test_c_stub_not_static(self):
        grader_dir = supervisor.c_grader_source([("int", "abs", ["int"])], "return abs(-1) == 1;", "1")
        self.assertIn("int moodit_f_abs(int a0) {", grader_dir)
        self.assertIn("#define abs moodit_f_abs", grader_dir)
        self.assertNotIn("static int moodit_f_abs", grader_dir)


    def test_rust_extraction_chains_are_linear(self):
        # Les CHAINES completes, pas seulement les motifs : `;pub(` et `;#[` repetes sur une
        # ligne tenaient rust_signatures et rust_without_main 8 a 12 s par cas pour 100 Ko.
        for src in (";pub(" * 20_000, ";#[" * 33_000):
            begin = time.perf_counter()
            supervisor.rust_signatures(supervisor.blank_code(src, rust=True))
            supervisor.rust_without_main(src)
            self.assertLess(time.perf_counter() - begin, 3.0)


    def test_harness_mentions_blanks_the_harness_once(self):
        # Revue #246 : le harnais était reblanchi pour CHAQUE nom soumis (3,8 s par cas pour
        # 4 000 fonctions soumises).
        harness = "// commentaire max\nreturn f(1) == 1 && g(2) == 2;\n" * 1_000
        with unittest.mock.patch.object(supervisor, "blank_code",
                                        wraps=supervisor.blank_code) as blank:
            supervisor._harness_words.cache_clear()
            hits = [n for n in ("f%d" % i for i in range(4_000)) if supervisor.harness_mentions(harness, n)]
            self.assertTrue(supervisor.harness_mentions(harness, "g"))
            self.assertFalse(supervisor.harness_mentions(harness, "max"))
        self.assertEqual([], hits)
        self.assertEqual(1, blank.call_count)

    def test_rust_visibility_and_attributes_still_recognised(self):
        self.assertEqual(
            supervisor.rust_signatures("pub(in crate::outils) fn f(a: i32) -> i32 { a }"),
            [("i32", "f", ["i32"])])
        renamed = supervisor.rust_without_main(
            "#[allow(dead_code)] #[inline] pub(crate) fn main() {}")
        self.assertIn("fn __moodit_student_main()", renamed)
        self.assertNotIn("fn main()", renamed)


class Review30Test(unittest.TestCase):
    """Une statique homonyme dans deux classes ne donne qu'UN bouchon (Java et C#)."""

    NL = chr(10)

    def test_java_same_static_in_nested_class(self):
        javap = self.NL.join([
            "Compiled from \"Solution.java\"",
            "public class Solution {",
            "  public static int calcul(int);",
            "}",
            "Compiled from \"Solution.java\"",
            "class Solution$Aide {",
            "  static int calcul(int);",
            "  static int autre(int);",
            "}", ""])
        method_list, _, _, _ = supervisor.java_api_model(javap, "Solution", "")
        self.assertEqual(method_list, [("int", "calcul", ["int"]), ("int", "autre", ["int"])])

class Review31Test(unittest.TestCase):
    """Bouchons objet bornes a LEUR classe, dans chaque langage ; en-tetes du noteur C/C++."""

    NL = chr(10)

    def test_rust_several_impl_blocks(self):
        src = self.NL.join(["pub struct R { l: i64 }", "impl R {",
                            "    pub fn new(l: i64) -> Self { R { l } }", "}",
                            "impl R {", "    pub fn aire(&self) -> i64 { self.l }", "}", ""])
        self.assertEqual(supervisor.rust_object_api(src), [("R", [("new", ["i64"])], [("i64", "aire", [])])])


    def test_c_grader_provides_math_and_bool_and_renames_stubs(self):
        grader_dir = supervisor.c_grader_source([("int", "arrondi", ["int"]), ("double", "f", ["double"]),
                                             ("double", "f", ["int"])],
                                            "return fabs(f(1.0) - 2.5) < 1e-9 && true;", "1")
        self.assertTrue(grader_dir.startswith("#include <math.h>" + self.NL + "#include <stdbool.h>"))
        self.assertIn("int moodit_f_arrondi(int a0) {", grader_dir)
        # Un seul #define par nom, meme surcharge ; place AVANT le harnais.
        self.assertEqual(grader_dir.count("#define f moodit_f_f"), 1)
        self.assertLess(grader_dir.index("#define arrondi moodit_f_arrondi"), grader_dir.index("moodit_harnais(void)"))


class CppClangModelTest(unittest.TestCase):
    """#116 : C et C++ — l'API vient de clang (cpp_api.py), pas d'une lecture du texte. Le
    superviseur VALIDE l'inventaire (CppModel) avant d'en générer le noteur et le serveur."""

    def test_real_inventory_gives_types_functions_and_std_exceptions(self):
        model = cpp_model()
        names = {t["name"] for t in model.types.values()}
        self.assertEqual({"Rect", "Carre"}, names)
        self.assertEqual(["f", "what"], [f["name"] for f in model.functions])
        rect = next(t for t in model.types.values() if t["name"] == "Rect")
        carre = next(t for t in model.types.values() if t["name"] == "Carre")
        self.assertTrue(rect["polymorphic"])
        self.assertEqual([["t", rect["usr"], []]], carre["pubbases"])
        self.assertIn("out_of_range", model.std_exceptions)
        self.assertTrue(supervisor.cpp_model_has_api(model))
        entries, params = supervisor.cpp_model_size(model)
        self.assertGreater(entries, 0)
        self.assertGreater(params, 0)

    def test_clang_reads_injected_names_and_the_nothrow_move_trait(self):
        # Lancé dans l'image C (libclang) : nom injecté `const Box &` = `Box<T>` (sans arguments,
        # il faisait planter le superviseur) ; trait `noexcept` du déplacement du VRAI type,
        # implicite compris (membre à copie seule : std::vector copie).
        try:
            import cpp_api
        except ImportError:
            self.skipTest("libclang absent : inventaire réel non lu")
        src = ("#include <deque>\n"
               "template <class T> struct Box { T v; Box(T x) : v(x) {} Box(const Box &o) : v(o.v) {}\n"
               "  bool same(const Box &o) const { return v == o.v; } };\n"
               "struct B { int v; B(int x) : v(x) {} B(const B &) : v(0) {} B(B &&o) noexcept : v(o.v) {} };\n"
               "struct C { C() {} C(const C &) {} };\n"
               "struct A1 { B b; C c; };\nstruct A2 { B b; };\nstruct A3 { B b; std::deque<int> d; };\n"
               "struct A4 { B b; ~A4() noexcept(false) {} };")
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.cpp")
            with open(path, "w", encoding="utf-8") as f:
                f.write(src)
            inv = cpp_api.inventory(path, cpp=True, gcc_dir=cpp_api.gcc_install_dir())
        by = {t["name"]: t for t in inv["types"]}
        same = next(m for m in by["Box"]["methods"] if m["name"] == "same")
        self.assertEqual(["cref", ["t", by["Box"]["usr"], [["tp", 0, 0]]]], same["params"][0][0])
        self.assertEqual({"Box": None, "B": True, "C": False, "A1": False, "A2": True, "A3": False,
                          "A4": False}, {n: t["nt"] for n, t in by.items()})
        model = supervisor.CppModel(inv)
        self.assertTrue(supervisor.cpp_move_inexact(model))      # Box : template, trait inconnu

    def test_hostile_inventory_entries_are_dropped_not_copied(self):
        base = json.loads(json.dumps(CPP_INV))
        rect = next(t for t in base["types"] if t["name"] == "Rect")
        bad_types = [
            dict(rect, usr="c:@S@A", name="A;system(1)"),
            dict(rect, usr="c:@S@B", name="moodit_x"),
            dict(rect, usr="c:@S@C", name="__C"),
            dict(rect, usr="c:@S@D", name="D", ns="pas une liste"),
            dict(rect, usr="c:@S@E", name="E", kind="union\n"),
            dict(rect, usr="c:@S@F", name="F", outer="c:@S@absent"),
            dict(rect, usr="c:@S@G", name="G", methods=["chaine", 3, None],
                 fields=[["liste"], {"name": "ok", "type": "int"}, {"name": "x y", "type": "int"}]),
            "pas un objet",
        ]
        base["types"] += bad_types
        base["functions"] += [
            {"name": "f2", "ret": ["t", "c:@S@inconnu", []], "params": [], "tparams": []},
            {"name": "f3", "ret": "int", "params": [["void", False]], "tparams": []},
            {"name": "f4", "ret": "int", "params": [], "tparams": [], "ns": ["a b"]},
            {"name": "f5", "ret": "int", "params": [], "tparams": [], "variadic": True},
            {"name": "operator<=>", "ret": "int", "params": [], "tparams": []},
            {"name": "f6", "ret": "int", "params": [], "tparams": []},     # sans `ns` : admis
            {"name": "main", "ret": "int", "params": [], "tparams": [], "ns": []},
            # Types composés mal formés : listes là où un nom est attendu, jamais une exception.
            {"name": "f7", "ret": ["t", ["liste"], []], "params": [], "tparams": []},
            {"name": "f8", "ret": "int", "params": [[["v", True], False]], "tparams": []},
            {"name": "f9", "ret": ["int"], "params": [], "tparams": [["value", "N", ["int"]]]},
            {"name": "f10", "ret": "int", "params": [[["cref", ["ptr", ["tp", 0, 5]]], False]],
             "tparams": [["type", "T"]]},
        ]
        base["usings"] += [["namespace", ["std;"]], ["autre", ["x"]], ["decl", "x"]]
        base["std_exceptions"] += ["bad_alloc", "runtime_error;"]
        model = cpp_model(base)
        self.assertEqual({"Rect", "Carre", "G"}, {t["name"] for t in model.types.values()})
        g = next(t for t in model.types.values() if t["name"] == "G")
        self.assertEqual([], g["methods"])
        self.assertEqual(["ok"], [f["name"] for f in g["fields"]])
        self.assertEqual(["f", "what", "f6"], [f["name"] for f in model.functions])
        self.assertEqual([], model.usings)
        self.assertNotIn("bad_alloc", model.std_exceptions)
        # Rien du texte écarté n'arrive dans les programmes générés.
        sources = (supervisor.cpp_grader_source(model, "return true;", "N")
                   + supervisor.cpp_server_source(model, ""))
        for word in ("system(1)", "moodit_x::", "__C", "union\n", "x y", "<=>"):
            self.assertNotIn(word, sources)
        # Un inventaire illisible donne un modèle vide, sans exception.
        for junk in (None, [], "x", {"types": "x", "functions": 3}):
            self.assertFalse(supervisor.cpp_model_has_api(supervisor.CppModel(junk)))

    def test_enclosing_chain_must_be_a_retained_plain_class(self):
        base = json.loads(json.dumps(CPP_INV))
        rect = next(t for t in base["types"] if t["name"] == "Rect")
        loop_a = dict(rect, usr="c:@S@LA", name="LA", outer="c:@S@LB")
        loop_b = dict(rect, usr="c:@S@LB", name="LB", outer="c:@S@LA")
        inner = dict(rect, usr="c:@S@Rect@S@In", name="In", outer=rect["usr"])
        base["types"] += [loop_a, loop_b, inner]
        model = cpp_model(base)
        self.assertNotIn("c:@S@LA", model.types)
        self.assertNotIn("c:@S@LB", model.types)
        self.assertEqual("::Rect::In", model.qual("c:@S@Rect@S@In"))

    def test_unused_names_the_grader_headers_declare_are_dropped_not_refused(self):
        # `class remove` d'aide que le harnais ne nomme pas : son bouchon heurtait remove() de
        # <stdio.h> et le noteur ne compilait pas. Écartée du modèle, types imbriqués compris.
        base = json.loads(json.dumps(CPP_INV))
        rect = next(t for t in base["types"] if t["name"] == "Rect")
        base["types"].append(dict(rect, usr="c:@S@Rect@S@In", name="In", outer=rect["usr"]))
        kept = supervisor.CppModel(supervisor.cpp_without_top_level(base, {"Rect", "what"}))
        self.assertEqual({"Carre"}, {t["name"] for t in kept.types.values()})
        # Une dérivée reste, sans la base écartée (le harnais qui en appelle une méthode héritée
        # ne compile pas : relecture, jamais un 0).
        self.assertEqual([], next(iter(kept.types.values()))["pubbases"])
        self.assertEqual(["f"], [f["name"] for f in kept.functions])
        self.assertIn("c:@S@Rect@S@In", [t["usr"] for t in base["types"]])   # copie : intact
        source = runner_source(supervisor.run_c_rpc)
        self.assertIn("model = CppModel(cpp_without_top_level(inv, hidden))", source)
        # Les trois sondes du cas partagent UNE échéance (C_PROBE_BUDGET_S de DockerEvaluator).
        self.assertEqual(3, source.count("deadline=probe_deadline"))

    def test_c_inventory_keeps_only_transportable_top_level_functions(self):
        inv = {"functions": [
            {"name": "f", "ret": "int", "params": [["int", False], ["long", False], ["double", False]]},
            {"name": "g", "ret": "long", "params": []},
            {"name": "h", "ret": "float", "params": []},
            {"name": "k", "ret": "int", "params": [[["ptr", "int"], False]]},
            {"name": "main", "ret": "int", "params": []},
            {"name": "moodit_x", "ret": "int", "params": []},
            {"name": "dans", "ret": "int", "params": [], "ns": ["n"]},
            {"name": "f", "ret": "int", "params": [["int", False], ["long", False], ["double", False]]},
            "pas un objet"]}
        self.assertEqual([("int", "f", ["int", "long", "double"]), ("long", "g", [])],
                         supervisor.c_api_functions(inv))
        self.assertEqual([], supervisor.c_api_functions(None))

    def test_inventory_output_is_read_capped_and_validated_as_json(self):
        work = tempfile.mkdtemp()
        try:
            path = os.path.join(work, "api.json")
            for content, expected in (('{"types": []}', {"types": []}), ("{tronqué", None), ("", None)):
                with open(path, "w", encoding="utf-8") as f:
                    f.write(content)
                self.assertEqual(expected, supervisor.read_json_capped(path))
            self.assertIsNone(supervisor.read_json_capped(os.path.join(work, "absent.json")))
            with open(path, "w", encoding="utf-8") as f:
                f.write(" " * (supervisor.JAVAP_CAP + 1))
            self.assertIsNone(supervisor.read_json_capped(path))
        finally:
            shutil.rmtree(work, ignore_errors=True)
        self.assertTrue(supervisor.cpp_inventory_aborted_message().startswith(supervisor.TOOL_ABORTED))

    def test_runner_reads_the_api_with_clang_and_shares_it_with_the_direct_check(self):
        # Inventaire par cas (C_INVENTORIES[case_index]), repris par la contre-vérification
        # directe : pas une seconde analyse par clang du même code soumis pour ce cas.
        source = runner_source(supervisor.run_c_rpc)
        self.assertIn('["python3", "-I", CPP_API, "--api", alone_src, ext]', source)
        self.assertIn("preexec_student_compile)", source[source.index('"--api"'):][:400])
        self.assertIn("preexec_compile)", source[source.index('"--discover"'):][:400])
        self.assertIn("C_INVENTORIES[case_index] = inv", source)
        self.assertIn("C_INVENTORIES.get(case_index)", inspect.getsource(supervisor.direct_check))
        self.assertTrue(os.path.isfile(supervisor.CPP_API))

    def test_generated_cpp_compiles_and_grades_with_the_real_compiler(self):
        # Conteneur runner C ou hôte avec g++ : noteur et serveur générés compilent.
        if not shutil.which("g++"):
            self.skipTest("g++ absent : couvert par l'intégration (RpcGradingIntegrationTest)")
        work = tempfile.mkdtemp()
        try:
            model = cpp_model()
            for name, text in (("noteur.cpp", supervisor.cpp_grader_source(
                    model, "Carre c; return c.aire(3) == 6 && f(2.5) == 2.5;", "N")),
                               ("serveur.cpp", supervisor.cpp_server_source(model, CPP_SRC))):
                with open(os.path.join(work, name), "w", encoding="utf-8") as f:
                    f.write(text)
                done = subprocess.run(["g++", "-std=c++20", "-fsyntax-only", name], cwd=work,
                                      capture_output=True, text=True, timeout=120)
                self.assertEqual(0, done.returncode, done.stderr[-2000:])
        finally:
            shutil.rmtree(work, ignore_errors=True)


class ReservedNamesTest(unittest.TestCase):
    """Une fonction soumise au nom d'un OUTIL du harnais (fabs, isnan, max en Go…) prenait sa
    place dans le noteur : une `fabs` qui renvoie 0 faisait passer tout harnais flottant."""

    def test_c_probe_uses_the_grader_headers_and_catches_macros(self):
        probe = supervisor.c_probe_source(["fabs", "isnan"])
        self.assertTrue(probe.startswith(supervisor.c_grader_header(False, student=False)))
        self.assertNotIn("<exception>", probe)
        # En C++, l'en-tête que le NOTEUR ajoute (<exception>) est sondé lui aussi.
        cpp_probe = supervisor.c_probe_source(["offsetof"], cpp=True)
        self.assertTrue(cpp_probe.startswith(supervisor.c_grader_header(True, student=False)))
        self.assertIn("#include <exception>", cpp_probe)
        for header in ("<stdio.h>", "<stdlib.h>", "<string.h>"):
            self.assertIn("#include " + header, probe)
        self.assertIn("#ifdef isnan\n#error moodit_reserve\n#endif\nint isnan;\n", probe)
        self.assertIn("int fabs;\n", probe)

    def test_c_reserved_names_with_the_real_compilers(self):
        # run_proc vide /tmp et tue les processus etudiants entre deux cas : neutralises ici,
        # sinon la sonde effacait son propre dossier temporaire (et le /tmp de la machine de CI).
        self.addCleanup(unittest.mock.patch.stopall)
        unittest.mock.patch.object(supervisor, "purge_shared_dirs", lambda: None).start()
        unittest.mock.patch.object(supervisor, "kill_student_survivors", lambda: None).start()
        compilers = [c for c in (("gcc", "-std=gnu17"), ("g++", "-std=c++20")) if shutil.which(c[0])]
        if not compilers:
            self.skipTest("gcc et g++ absents")
        for compiler, std in compilers:
            with self.subTest(compiler=compiler), tempfile.TemporaryDirectory() as d:
                found = supervisor.c_reserved_names(
                    ["moitie", "fabs", "sqrt", "isnan", "abs", "true", "f", "fabs"],
                    compiler, std, d, dict(os.environ))
                self.assertEqual(found, ["fabs", "sqrt", "isnan", "abs", "true"])
                self.assertEqual(supervisor.c_reserved_names(["moitie", "f"], compiler, std, d,
                                                             dict(os.environ)), [])
                # `offsetof` (macro de <cstddef>, qu'apporte le <exception> du noteur C++) :
                # refusé en C++, où le harnais le voit ; libre en C, où il ne le voit pas.
                self.assertEqual(supervisor.c_reserved_names(["offsetof"], compiler, std, d,
                                                             dict(os.environ)),
                                 ["offsetof"] if compiler == "g++" else [])
                # `timeval` (structure des en-têtes) : libre pour une fonction, refusé pour une
                # classe C++ (son bouchon redéfinirait la structure).
                self.assertEqual(supervisor.c_reserved_names(["timeval"], compiler, std, d,
                                                             dict(os.environ)), [])
                # Type (classe C++, ou structure soumise du programme direct, en C aussi).
                self.assertEqual(supervisor.c_reserved_names(
                    ["timeval"], compiler, std, d, dict(os.environ), {"timeval"}), ["timeval"])

    def test_c_implementation_reserved_names(self):
        # `HUGE_VAL` se developpe en `__builtin_huge_val ()` : une fonction soumise de ce nom,
        # renommee par #define dans le noteur, detournait la constante vers le code note.
        names = ["__builtin_huge_val", "_Exit", "a__b", "moitie", "_x", "f_", "__builtin_huge_val"]
        # C : seulement en tête ; C++ : `__` n'importe où dans le nom.
        self.assertEqual(supervisor.c_implementation_reserved(names),
                         ["__builtin_huge_val", "_Exit"])
        self.assertEqual(supervisor.c_implementation_reserved(names, cpp=True),
                         ["__builtin_huge_val", "_Exit", "a__b"])

    def test_c_reserved_names_refuses_implementation_names_without_compiling(self):
        calls = []
        self.addCleanup(unittest.mock.patch.stopall)
        unittest.mock.patch.object(
            supervisor, "run_proc", lambda *a, **k: calls.append(a) or (0, False)).start()
        with tempfile.TemporaryDirectory() as d:
            found = supervisor.c_reserved_names(["__builtin_isnan", "moitie"], "gcc",
                                                "-std=gnu17", d, {})
        self.assertEqual(found, ["__builtin_isnan"])
        self.assertEqual(len(calls), 1)    # une seule sonde, pour le nom ordinaire


    def test_implementation_reserved_follows_each_language(self):
        # C : réservé seulement EN TÊTE (`__…`, `_Majuscule…`) ; C++ : aussi tout nom qui
        # CONTIENT `__`. `aide__calc` est donc libre en C, réservé en C++.
        names = ["aide__calc", "__x", "_Exit", "_x", "f_", "moitie"]
        self.assertEqual(["__x", "_Exit"], supervisor.c_implementation_reserved(names))
        self.assertEqual(["aide__calc", "__x", "_Exit"],
                         supervisor.c_implementation_reserved(names, cpp=True))
        message = supervisor.implementation_reserved_message(["aide__calc"], cpp=True)
        self.assertTrue(message.startswith("Identifiant réservé au compilateur : la fonction « aide__calc »"))
        self.assertIn("contient « __ »", message)
        self.assertNotIn("bibliothèque", message)
        self.assertNotIn("contient", supervisor.implementation_reserved_message(["__x"]))
        self.assertIn("la classe « _Rect »", supervisor.implementation_reserved_message(
            ["_Rect"], cpp=True, classes={"_Rect"}))

    def test_implementation_reserved_only_for_names_the_harness_uses(self):
        # `aide__calc` que le harnais n'appelle pas : le détournement passe par le #define du
        # noteur, réservé aux noms qu'il emploie. Refusée, elle portait en plus un motif faux
        # (« fourni par la bibliothèque standard »). Le contrôle porte sur `harness_names`.
        source = runner_source(supervisor.run_c_rpc)
        self.assertIn('c_implementation_refusal(harness_names, ext == "cpp", classes)', source)
        self.assertNotIn("c_implementation_reserved([ident for _, ident, _ in method_list])", source)
        # Le cas reproduit : C, `int aide__calc(int x)` et `int doubler(int x)`, harnais
        # `return doubler(3) == 6;` — harness_names ne contient que `doubler`.
        harness = "return doubler(3) == 6;"
        named = [n for n in ("aide__calc", "doubler") if supervisor.harness_mentions(harness, n)]
        self.assertEqual(["doubler"], named)
        self.assertIsNone(supervisor.c_implementation_refusal(named))
        # Nommé par le harnais : refus au bon motif, selon la règle du langage.
        self.assertIsNone(supervisor.c_implementation_refusal(["aide__calc"]))          # C
        self.assertIn("Identifiant réservé au compilateur",
                      supervisor.c_implementation_refusal(["aide__calc"], cpp=True))    # C++
        self.assertIn("la fonction « __calc »", supervisor.c_implementation_refusal(["__calc"]))
        self.assertIn("la classe « _Pile »", supervisor.c_implementation_refusal(
            ["_Pile"], cpp=True, classes={"_Pile"}))
        self.assertIn('impl = c_implementation_reserved(names, cpp=compiler != "gcc")',
                      inspect.getsource(supervisor.c_reserved_names))

    def test_message_names_every_offender(self):
        one = supervisor.reserved_name_message(["fabs"], "la bibliothèque standard")
        self.assertIn("« fabs » est déjà fourni au harnais par la bibliothèque standard", one)
        many = supervisor.reserved_name_message(["max", "min"], "x")
        self.assertIn("« max », « min » sont déjà fournis au harnais", many)
        # Une CLASSE C++ (bouchon de classe du noteur) n'est pas appelée « fonction ».
        klass = supervisor.reserved_name_message(["remove"], "la bibliothèque standard",
                                                 classes={"remove"})
        self.assertTrue(klass.startswith("Nom de classe réservé : « remove »"))
        self.assertNotIn("fonction", klass)
        mixed = supervisor.reserved_name_message(["abs", "time"], "x", classes={"time"})
        self.assertTrue(mixed.startswith("Noms réservés : "))

    def test_messages_agree_in_number(self):
        # Singulier et pluriel ACCORDÉS : « Nom de fonction réservé : « max », « min » sont… votre
        # fonction… renommez-la » ne se lisait pas.
        one = supervisor.reserved_name_message(["fabs"], "la bibliothèque standard")
        self.assertTrue(one.startswith("Nom de fonction réservé : « fabs » est déjà fourni"))
        self.assertIn("votre fonction de celle-ci ; renommez-la.", one)
        many = supervisor.reserved_name_message(["max", "min"], "x")
        self.assertTrue(many.startswith("Noms de fonctions réservés : « max », « min » sont déjà fournis"))
        self.assertIn("vos fonctions de celles-ci ; renommez-les.", many)
        classes = supervisor.reserved_name_message(["remove", "time"], "x", classes={"remove", "time"})
        self.assertTrue(classes.startswith("Noms de classes réservés : "))
        self.assertIn("vos classes de celles-ci ; renommez-les.", classes)
        mixed = supervisor.reserved_name_message(["abs", "time"], "x", classes={"time"})
        self.assertIn("vos fonctions et classes de celles-ci ; renommez-les.", mixed)
        single = supervisor.implementation_reserved_message(["__x"])
        self.assertTrue(single.startswith("Identifiant réservé au compilateur : la fonction « __x »"))
        self.assertIn("le harnais l'emploie ; renommez-le.", single)
        plural = supervisor.implementation_reserved_message(["__x", "_Y"], cpp=True, classes={"_Y"})
        self.assertTrue(plural.startswith(
            "Identifiants réservés au compilateur : la fonction « __x », la classe « _Y »"))
        self.assertIn("le harnais les emploie ; renommez-les.", plural)
        # Nom NEUTRE (pas forcément une fonction) et destinataire : le programme de correction.
        neutral_one = supervisor.reserved_name_message(
            ["stdout"], "la bibliothèque standard", neutral=True,
            recipient="programme de correction")
        self.assertEqual("Nom réservé : « stdout » est déjà fourni au programme de correction par "
                         "la bibliothèque standard. Le programme de correction ne pourrait pas "
                         "le distinguer du vôtre ; renommez-le.", neutral_one)
        neutral_many = supervisor.reserved_name_message(
            ["string", "true"], "le langage Go (identifiant prédéclaré)", neutral=True,
            recipient="programme de correction")
        self.assertEqual("Noms réservés : « string », « true » sont déjà fournis au programme de "
                         "correction par le langage Go (identifiant prédéclaré). Le programme de "
                         "correction ne pourrait pas les distinguer des vôtres ; renommez-les.",
                         neutral_many)
        self.assertTrue(supervisor.reserved_name_message(["strings"], "p", neutral=True)
                        .startswith("Nom réservé : « strings » est déjà fourni au harnais par p."))
        # Appelants réels : types et constantes Go, données de la libc lues par nm.
        go = supervisor.go_refusal(supervisor.GoModel(
            {"top_names": ["string", "error", "Somme"]}), "return Somme(1) == 1")
        self.assertTrue(go.startswith("Noms réservés : « string », « error » sont déjà fournis au "
                                      "programme de correction par le langage Go"), go)
        self.assertNotIn("fonction", go)
        linked = supervisor.c_linked_symbols_message(supervisor.c_symbols_defined_in_binary(
            ["0000000000404040 B stdout\n"]))
        self.assertTrue(linked.startswith("Nom réservé : « stdout » est déjà fourni au programme "
                                          "de correction par la bibliothèque standard."), linked)
        self.assertNotIn("fonction", linked)
        self.assertNotIn("harnais", linked)
        package = supervisor.go_package_message(["strings"])
        self.assertTrue(package.startswith("Nom réservé : « strings » est déjà fourni au harnais "
                                           "par un paquet Go importé pour le harnais."), package)
        # Et les run_*_rpc passent bien par ces fonctions d'aide (et plus par l'ancien appel
        # direct, au texte « fonction » adressé au harnais).
        go_source = inspect.getsource(supervisor.go_refusal)
        self.assertIn("go_predeclared_message(reserved)", go_source)
        self.assertIn("go_package_message(packages)", go_source)
        self.assertIn("go_refusal(model, harness)", runner_source(supervisor.run_go_rpc))
        c_source = runner_source(supervisor.run_c_rpc)
        self.assertIn("c_linked_symbols_message(linked)", c_source)
        self.assertNotIn("reserved_name_message(\n                    linked", c_source)
        self.assertNotIn("reserved_name_message(linked", c_source)
        self.assertNotIn("dont le programme de correction se sert", c_source)
        # (L'autre appel de run_c_rpc, la sonde des noms de l'en-tête, reste direct : fonctions
        # et classes du harnais, destinataire le harnais.)
        self.assertEqual(1, c_source.count("reserved_name_message("))
        java_source = inspect.getsource(supervisor.run_java_rpc)
        self.assertIn("java_shadowed_message(shadowed)", java_source)
        self.assertNotIn("reserved_name_message(", java_source)
        self.assertNotIn("Nom de classe réservé", java_source)
        # Java (classes de java.lang employées par le harnais) : même accord.
        java_one = supervisor.java_shadowed_message(["Math"])
        self.assertEqual("Nom de classe réservé : « Math » est déjà fourni au harnais par "
                         "java.lang. Le harnais ne pourrait pas distinguer votre classe de "
                         "celle-ci ; renommez-la.", java_one)
        java_many = supervisor.java_shadowed_message(["Math", "StringBuffer"])
        self.assertEqual("Noms de classes réservés : « Math », « StringBuffer » sont déjà fournis "
                         "au harnais par java.lang. Le harnais ne pourrait pas distinguer vos "
                         "classes de celles-ci ; renommez-les.", java_many)


class NamedLimitsTest(unittest.TestCase):
    """Constantes nommées au premier niveau, que le miroir Java relit : leurs valeurs, et leur
    emploi à TOUS leurs sites (texte rendu identique octet pour octet)."""

    def test_values(self):
        self.assertEqual(10, supervisor.VM_FLOOR_S)
        self.assertEqual(10, supervisor.DEFAULT_RUN_TIMEOUT_S)
        self.assertEqual(60, supervisor.MAX_RUN_TIMEOUT_S)
        # ExecutionService.SUPERVISOR_TRUNCATION_MARKER, au caractère près.
        self.assertEqual("(sortie tronquée au milieu", supervisor.TRUNCATION_MARKER)

    def test_every_site_uses_the_names(self):
        source = inspect.getsource(supervisor)
        # Le libellé n'est écrit qu'une fois : dans la constante.
        self.assertEqual(1, source.count("sortie tronquée au milieu"))
        self.assertNotRegex(source, r"max\(timeout_s, 10\)")
        for runner in (supervisor.exec_main, supervisor.main):
            with self.subTest(runner=runner.__name__):
                self.assertIn("max(timeout_s, VM_FLOOR_S)", runner_source(runner))

    def test_rendered_text_is_unchanged(self):
        big = "x" * 300
        bounded = supervisor.bound_json("\x01" * 5000, ceiling=1200)
        self.assertIn("\n… (sortie tronquée au milieu : trop de caractères de contrôle)\n", bounded)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sortie")
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(big)
            self.assertIn("\n… (sortie tronquée au milieu : 300 octets)\n",
                          supervisor.read_capped(path, 100))
        # Troisième site : la pompe bornée (drain_pipe).
        self.assertIn("\n… (sortie tronquée au milieu : 23 octets)\n".encode(),
                      DrainPipeTruncationTest.drain(
                          [b"aaaa\nbbbb", b"cc\n", b"dddd\n", b"NONCE\n"], cap=8, tail_bytes=6))


class GraderNonceWriteTest(unittest.TestCase):
    """Le stderr du noteur est un FICHIER, `grader.err`, sur le tmpfs du noteur (GRADER_PRIVATE),
    ouvert par root et passé au noteur en descripteur : sur ce tmpfs plein, l'écriture du nonce
    échoue. Le noteur doit quand même sortir en 0 (grader_output_lost → cas interrompu, panne de
    plateforme) : `eprintln!` (Rust) paniquait, sortie 101 ; mono (C#) levait une IOException,
    sortie 1. Mesuré dans les images ; Java, Go et C/C++ sortaient déjà en 0."""

    def test_rust_nonce_path_never_panics(self):
        source = supervisor.rust_grader_source([], "true", "NONCE42")
        main = source[source.index("fn main()"):]
        self.assertNotIn("eprintln!", main)          # ni le nonce, ni le crochet de panique
        self.assertNotIn(".unwrap()", main[main.index("if ok"):])
        self.assertIn('let _ = writeln!(moodit_err, "NONCE42");', main)

    def test_csharp_nonce_write_is_guarded(self):
        source = supervisor.cs_grader_source("return true;", "NONCE42")
        verdict = source[source.index("if (ok) {"):]
        block = verdict[:verdict.index("return 0;") + len("return 0;")]
        order = [block.index(part) for part in ("try {", "Erreur().WriteLine(nonce);",
                                                "Erreur().Flush();", "catch (Exception)",
                                                "return 0;")]
        self.assertEqual(sorted(order), order)
        # Dans le MÊME bloc : aucune accolade entre `try {` et `} catch` hormis celles du try,
        # l'écriture du nonce et le flush à l'intérieur, `return 0;` juste après le catch.
        self.assertRegex(block, r"try \{[^{}]*Erreur\(\)\.WriteLine\(nonce\);[^{}]*"
                                r"Erreur\(\)\.Flush\(\);[^{}]*\} catch \(Exception\) \{\s*\}"
                                r"\s*return 0;$")
        # Flux réels saisis AVANT le harnais ; sa sortie standard ne va plus au code soumis.
        self.assertIn("CANAL = Console.Out;\n        ERREUR = Console.Error;\n"
                      "        Console.SetOut(global::System.IO.TextWriter.Null);", source)

    def test_graders_exit_zero_when_stderr_is_full(self):
        # /dev/full : toute écriture échoue en ENOSPC, comme un tmpfs plein. Chaque partie ne
        # s'exécute que si son compilateur est présent : la CI lance ce fichier sur l'HÔTE, qui a
        # rustc (partie Rust exécutée) mais pas mcs/mono (partie C# ignorée). Dans le conteneur,
        # le stderr du noteur est `grader.err`, un fichier du tmpfs du noteur (GRADER_PRIVATE)
        # ouvert par root et passé en descripteur — pas un tube —, hors d'atteinte du code
        # soumis : ce n'est plus lui qui peut remplir le disque sous ce jeton (cf.
        # RunnerSandboxIntegrationTest.full_workspace_does_not_cost_the_verdict*). Reste une
        # saturation de ce tmpfs par la plateforme : le noteur sort en 0, le cas est interrompu.
        checks = []
        if shutil.which("rustc"):
            checks.append(("noteur.rs", supervisor.rust_grader_source([], "true", "NONCE42"),
                           ["rustc", "--edition", "2021", "noteur.rs", "-o", "noteur"], ["./noteur"]))
        if shutil.which("mcs") and shutil.which("mono"):
            checks.append(("noteur.cs", supervisor.cs_grader_source("return true;", "NONCE42"),
                           ["mcs", "-main:MooditGrader", "-out:noteur.exe", "noteur.cs"],
                           ["mono", "noteur.exe"]))
        if not checks or not os.path.exists("/dev/full"):
            self.skipTest("ni rustc ni mcs, ou pas de /dev/full : noteurs non exécutés")
        work = tempfile.mkdtemp()
        try:
            for name, source, build, run in checks:
                with self.subTest(noteur=name):
                    with open(os.path.join(work, name), "w", encoding="utf-8") as f:
                        f.write(source)
                    built = subprocess.run(build, cwd=work, capture_output=True, text=True,
                                           timeout=300)
                    self.assertEqual(0, built.returncode, built.stdout[-800:] + built.stderr[-800:])
                    with open("/dev/full", "wb") as full:
                        ran = subprocess.run(run, cwd=work, stdout=subprocess.DEVNULL,
                                             stderr=full, timeout=60)
                    self.assertEqual(0, ran.returncode)
        finally:
            shutil.rmtree(work, ignore_errors=True)


class CoreDumpLimitTest(unittest.TestCase):
    """Aucun core dump : sans ulimit, le conteneur démarrait à RLIMIT_CORE 0 souple mais illimité
    dur (mesuré) ; DockerSandbox.CORE_LIMIT_BYTES pose maintenant 1/1 dès le démarrage, et
    forbid_core_dumps la repose sur chaque lancement (filet). Avec un core_pattern en tube, le noyau
    lancerait sinon le programme de l'HÔTE à chaque plantage volontaire. 1, en limite dure, est la
    valeur que le noyau traite à part."""

    def test_every_launch_forbids_core_dumps(self):
        self.assertEqual(1, supervisor.CORE_LIMIT)
        self.assertIn("forbid_core_dumps()", inspect.getsource(supervisor.oom_victim_first))
        # Tout lancement passe par oom_victim_first : chaque APPEL subprocess (et non chaque
        # `preexec_fn=` présent — un lancement écrit sans lui échappait au compte) porte
        # `preexec_fn=oom_victim_first(` dans ses arguments.
        source = inspect.getsource(supervisor)
        calls = list(re.finditer(r"subprocess\.(?:run|Popen|call|check_call|check_output)\(",
                                 source))
        self.assertTrue(calls)
        for call in calls:
            depth, end = 1, call.end()
            while depth:
                depth += {"(": 1, ")": -1}.get(source[end], 0)
                end += 1
            arguments = source[call.end():end]
            line = source.count("\n", 0, call.start()) + 1
            with self.subTest(ligne=line):
                self.assertIn("preexec_fn=oom_victim_first(", arguments)
        self.assertEqual(len(calls), source.count("preexec_fn=oom_victim_first("))
        self.assertEqual(len(calls), len(re.findall(r"preexec_fn=", source)))
        # Chaque os.fork() : son bloc FILS (`if pid == 0:`, jusqu'au retour à l'indentation du
        # `if`) passe par mark_oom_victim — fils du PID 1, il hériterait sinon de -1000.
        forks = [m.start() for m in re.finditer(r"os\.fork\(\)", source)]
        self.assertTrue(forks)
        for at in forks:
            line = source.count("\n", 0, at) + 1
            with self.subTest(fork=line):
                child = re.compile(r"\n( *)if pid == 0:\n").search(source, at)
                self.assertIsNotNone(child)
                self.assertLess(source.count("\n", at, child.start()), 2)   # juste après le fork
                indent = len(child.group(1))
                body = []
                for text in source[child.end():].split("\n"):
                    if text.strip() and len(text) - len(text.lstrip()) <= indent:
                        break
                    body.append(text)
                self.assertIn("mark_oom_victim(", "\n".join(body))

    @unittest.skipUnless(hasattr(os, "fork") and sys.platform.startswith("linux"),
                         "fork + rlimit : Linux seulement")
    def test_child_gets_a_hard_limit_of_one(self):
        import resource
        read, write = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                supervisor.forbid_core_dumps()
                limits = resource.getrlimit(resource.RLIMIT_CORE)
                try:
                    os.setuid(65534)        # sans CAP_SYS_RESOURCE, comme l'étudiant
                except OSError:
                    pass
                try:
                    resource.setrlimit(resource.RLIMIT_CORE, (resource.RLIM_INFINITY,) * 2)
                    raised = "releve"
                except (ValueError, OSError):
                    raised = "refuse"
                os.write(write, ("%d %d %s" % (limits[0], limits[1], raised)).encode())
            finally:
                os._exit(0)
        os.close(write)
        os.waitpid(pid, 0)
        soft, hard, raised = os.read(read, 100).decode().split()
        os.close(read)
        self.assertEqual(("1", "1"), (soft, hard))
        if os.geteuid() == 0:
            self.assertEqual("refuse", raised)


class HiddenCaseDirsTest(unittest.TestCase):
    """Dossiers de cas aux noms IMPRÉVISIBLES, dans un cases/ non listable : par l'index
    (cwd, `ls /box/cases`), le code soumis reconnaissait le canari « pass » (toujours en N,
    le « fail » en N+1) et pouvait le geler seul — « indetermines », jamais « incoherents »."""

    def setUp(self):
        supervisor.CASE_DIRS.clear()
        self.addCleanup(supervisor.CASE_DIRS.clear)

    def test_names_are_random_and_map_back_to_each_index(self):
        with tempfile.TemporaryDirectory() as box:
            for i in range(4):
                os.makedirs(os.path.join(box, "cases", str(i), "src"))
                with open(os.path.join(box, "cases", str(i), "src", "marque"), "w") as f:
                    f.write(str(i))
            with unittest.mock.patch.object(supervisor, "BOX", box), \
                    unittest.mock.patch.object(supervisor.os, "chown", lambda *a, **k: None,
                                               create=True):
                supervisor.hide_case_dirs([{"index": i} for i in range(4)])
                names = sorted(os.listdir(os.path.join(box, "cases")))
                for i in range(4):
                    path = supervisor.case_dir_of(i)
                    name = os.path.basename(path)
                    # Le cwd du cas ne révèle pas l'index : 128 bits aléatoires, pas de chiffre seul.
                    self.assertRegex(name, r"^[0-9a-f]{32}$")
                    self.assertNotEqual(str(i), name)
                    with open(os.path.join(path, "src", "marque")) as f:
                        self.assertEqual(str(i), f.read())
                self.assertEqual(4, len(set(names)))
                self.assertFalse(any(n.isdigit() for n in names))
                if os.name == "posix":
                    self.assertEqual(0o711, stat.S_IMODE(os.stat(os.path.join(box, "cases")).st_mode))
        self.assertEqual(0o711, supervisor.CASES_ROOT_MODE)

    def test_every_case_path_goes_through_the_mapping(self):
        source = inspect.getsource(supervisor)
        # Plus aucun chemin de cas bâti sur l'index, hors du repli de case_dir_of.
        self.assertEqual(1, len(re.findall(r'os\.path\.join\(BOX, "cases", str\(', source)))
        main = inspect.getsource(supervisor.main)
        self.assertLess(main.index("hide_case_dirs(cases)"), main.index("substitute_placeholders("))
        self.assertIn("CASES_ROOT_MODE", inspect.getsource(supervisor.prep_run))
        self.assertNotIn("0o755)\n", inspect.getsource(supervisor.prep_run).split(
            "os.chmod(case_dir, 0o755)")[1])

    def test_case_dirs_are_fresh_copies_made_in_a_random_order(self):
        # Un RENOMMAGE gardait l'inode de la copie d'arrivée (wait_for_files, ordre du dossier
        # déposé : l'index sur xfs/btrfs), et `(ino(".") - ino("/box/cases") - 1) / 4` rendait
        # l'index au code soumis. Chaque cas est recopié (inodes neufs) dans un ordre tiré au
        # sort par random.SystemRandom, puis l'original est supprimé.
        shuffled = []

        class FakeRandom:
            def shuffle(self, items):
                items.reverse()             # ordre « tiré » : l'inverse des index
                shuffled.append([c["index"] for c in items])

        with tempfile.TemporaryDirectory() as box:
            originals = {}
            for i in range(3):
                os.makedirs(os.path.join(box, "cases", str(i), "src"))
                with open(os.path.join(box, "cases", str(i), "src", "marque"), "w") as f:
                    f.write(str(i))
                os.chmod(os.path.join(box, "cases", str(i), "src", "marque"), 0o640)
                originals[i] = os.stat(os.path.join(box, "cases", str(i))).st_ino
            copied = []
            real_copy = supervisor.copy_case_tree

            def record(source, target):
                copied.append(os.path.basename(source))
                real_copy(source, target)

            with unittest.mock.patch.object(supervisor, "BOX", box), \
                    unittest.mock.patch.object(supervisor.random, "SystemRandom", FakeRandom), \
                    unittest.mock.patch.object(supervisor, "copy_case_tree", record), \
                    unittest.mock.patch.object(supervisor.os, "chown", lambda *a, **k: None,
                                               create=True):
                supervisor.hide_case_dirs([{"index": i} for i in range(3)])
                self.assertEqual([[2, 1, 0]], shuffled)
                # L'ordre TIRÉ, pas celui des index (la copie récursive passe aussi par src/).
                self.assertEqual(["2", "1", "0"], [c for c in copied if c != "src"])
                for i in range(3):
                    path = supervisor.case_dir_of(i)
                    self.assertFalse(os.path.lexists(os.path.join(box, "cases", str(i))))
                    if os.name == "posix":
                        # Un dossier NEUF, pas l'original renommé (qui existait encore pendant
                        # la copie : son inode ne peut pas avoir été repris).
                        self.assertNotEqual(originals[i], os.stat(path).st_ino)
                        self.assertEqual(0o640, stat.S_IMODE(
                            os.stat(os.path.join(path, "src", "marque")).st_mode))
                    with open(os.path.join(path, "src", "marque")) as f:
                        self.assertEqual(str(i), f.read())
        self.assertNotIn("os.rename(", inspect.getsource(supervisor.hide_case_dirs))

    def test_original_case_dir_left_in_place_is_a_platform_failure(self):
        # remove_tree ne lève jamais : un original resté sous cases/<index> (harnais lisible,
        # nom = index) ne doit pas passer en silence.
        with tempfile.TemporaryDirectory() as box:
            os.makedirs(os.path.join(box, "cases", "0", "src"))
            with unittest.mock.patch.object(supervisor, "BOX", box), \
                    unittest.mock.patch.object(supervisor, "remove_tree", lambda path: None), \
                    unittest.mock.patch.object(supervisor.os, "chown", lambda *a, **k: None,
                                               create=True):
                with self.assertRaises(OSError):
                    supervisor.hide_case_dirs([{"index": 0}])

    def test_case_dir_is_removed_after_each_case(self):
        # after_case_cleanup libère TOUT le dossier du cas — par son nom aléatoire (CASE_DIRS),
        # pas par cases/<index>, qui n'existe plus : un work/ ou un TMPDIR rempli par le code
        # soumis survivait sinon au cas, saturait /box et restait lisible au cas suivant
        # (cf. RunnerSandboxIntegrationTest.shared_tmpfs_are_purged_between_cases).
        supervisor.CASE_DIRS.update({0: "/box/cases/aaaa", 1: "/box/cases/bbbb"})
        removed = []
        with unittest.mock.patch.object(supervisor, "remove_tree", removed.append), \
                unittest.mock.patch.object(supervisor, "kill_student_survivors", lambda: None), \
                unittest.mock.patch.object(supervisor, "purge_shared_dirs", lambda: None), \
                unittest.mock.patch.object(supervisor, "reset_go_student_dirs",
                                           lambda **k: None):
            supervisor.after_case_cleanup("c", {"index": 1})
            supervisor.after_case_cleanup("go", {"index": 0})
        # Avec chacun, le dossier privé du noteur du même cas, sur son tmpfs.
        self.assertEqual(["/box/cases/bbbb", os.path.join(supervisor.GRADER_PRIVATE, "bbbb"),
                          "/box/cases/aaaa", os.path.join(supervisor.GRADER_PRIVATE, "aaaa")],
                         removed)

    @unittest.skipUnless(hasattr(os, "fork") and os.name == "posix" and os.geteuid() == 0,
                         "root requis (setuid vers l'UID étudiant) ; jamais lancé par la CI, qui "
                         "exécute test_supervisor.py sur l'hôte non root — couvert par "
                         "RunnerSandboxIntegrationTest.case_directories_do_not_reveal_the_canaries "
                         "(cases/ non listable, vérifié dans le vrai conteneur)")
    def test_student_uid_cannot_list_cases(self):
        with tempfile.TemporaryDirectory() as box:
            os.chmod(box, 0o755)
            for i in range(3):
                os.makedirs(os.path.join(box, "cases", str(i)))
            with unittest.mock.patch.object(supervisor, "BOX", box):
                supervisor.hide_case_dirs([{"index": i} for i in range(3)])
                case0 = supervisor.case_dir_of(0)
                os.chmod(case0, 0o755)
                read, write = os.pipe()
                pid = os.fork()
                if pid == 0:
                    try:
                        os.setgid(65534)
                        os.setuid(65534)
                        try:
                            os.listdir(os.path.join(box, "cases"))
                            listed = "liste"
                        except PermissionError:
                            listed = "refuse"
                        os.chdir(case0)             # traversable : le cas atteint son dossier
                        os.write(write, (listed + " " + os.getcwd()).encode())
                    finally:
                        os._exit(0)
                os.close(write)
                os.waitpid(pid, 0)
                listed, cwd = os.read(read, 4096).decode().split(" ", 1)
                os.close(read)
        self.assertEqual("refuse", listed)
        self.assertNotEqual("0", os.path.basename(cwd))


class GraderPrivateDirTest(unittest.TestCase):
    """Tout ce qui dépend du harnais ou du noteur vit sur le tmpfs du noteur (GRADER_PRIVATE),
    un dossier par cas (0710 root:<gid du noteur>), jamais dans case_dir, le cwd du code soumis,
    ni ailleurs dans /box. Dans case_dir, en 0755, `ls` et `stat` en montraient la présence
    (sonde : cas réel seulement) et la taille (source et binaire du noteur) ; dans un
    sous-dossier fermé de case_dir, leurs créations prenaient encore des numéros au compteur
    d'inodes de /box et décalaient ceux des fichiers du code soumis créés ensuite. Dans les deux
    cas, un canari se distinguait d'un cas réel dès le démarrage du code soumis."""

    RUNNERS = ("run_java_rpc", "run_csharp_rpc", "run_rust_rpc", "run_c_rpc", "run_go_rpc",
               "finish_rpc_pair", "c_reserved_names")

    def setUp(self):
        self.fs = tempfile.mkdtemp()
        self.addCleanup(supervisor.remove_tree, self.fs)
        patcher = unittest.mock.patch.object(supervisor, "GRADER_PRIVATE", self.fs)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_no_grader_file_is_built_in_the_case_dir(self):
        for name in self.RUNNERS:
            with self.subTest(runner=name):
                source = runner_source(getattr(supervisor, name))
                self.assertIsNone(re.search(
                    r'os\.path\.join\(case_dir, "(noteur|not_|grader|nc\.|sonde)', source))
                self.assertNotIn("grader_dir(case_dir", source)
        # Les sorties de la compilation du NOTEUR (cc.*, avertissements du harnais) aussi.
        for name in ("run_rust_rpc", "run_c_rpc", "run_go_rpc"):
            with self.subTest(runner=name):
                self.assertIn('out_dir = case_dir if label == "code soumis" else private',
                              runner_source(getattr(supervisor, name)))
        self.assertIn('outputs = (os.path.join(private, "cc.out"), os.path.join(private, "cc.err"))',
                      runner_source(supervisor.run_csharp_rpc))
        for name in ("run_java_rpc", "finish_rpc_pair"):
            with self.subTest(runner=name):
                source = runner_source(getattr(supervisor, name))
                self.assertIn('os.path.join(private, "grader.err")', source)
                # Ouvert au noteur juste avant le lancement du couple.
                self.assertLess(source.index("grader_private_ready(case_dir)"),
                                source.index("run_pair("))

    def test_grader_tools_work_on_the_grader_fs(self):
        # Compilation du noteur (et sondes) avec l'environnement du noteur : sous base_env, gcc
        # posait ses fichiers temporaires dans case_dir/tmp_build et `go build` son cache dans
        # /box/gocache — des créations dans /box, entre celles du code soumis.
        for name in ("run_java_rpc", "run_csharp_rpc", "run_rust_rpc", "run_c_rpc",
                     "run_go_rpc", "c_reserved_names"):
            with self.subTest(runner=name):
                source = runner_source(getattr(supervisor, name))
                self.assertIn("grader_build_env(case_dir, env)", source)
                self.assertNotIn('"harnais", case_dir, env', source)
                self.assertNotIn("case_dir, env, remaining", source)
        # Java : le javac du noteur tourne dans son dossier privé (celui du serveur RPC, code
        # soumis seul, reste dans le dossier du cas, comme pour tous les cas).
        self.assertIn("private, grader_build_env(case_dir, env), COMPILE_TIMEOUT_S",
                      inspect.getsource(supervisor.run_java_rpc))

    def test_private_path_is_on_the_grader_fs_named_after_the_case(self):
        self.assertEqual(os.path.join(self.fs, "abc"),
                         supervisor.grader_private_path(os.path.join("box", "cases", "abc")))
        self.assertEqual(os.path.join(self.fs, "abc"),
                         supervisor.grader_private_path(os.path.join("box", "cases", "abc") + os.sep))

    def test_private_dir_is_traversable_by_the_grader_only(self):
        with tempfile.TemporaryDirectory() as case_dir:
            with unittest.mock.patch.object(supervisor, "set_owner_mode") as owner:
                path = supervisor.grader_private_ready(case_dir)
            self.assertEqual(os.path.join(self.fs, os.path.basename(case_dir)), path)
            self.assertTrue(os.path.isdir(path))
            owner.assert_called_once_with(path, 0, supervisor.grader_uid(), 0o710, 0o710)
            # Rien dans le dossier du cas.
            self.assertEqual([], os.listdir(case_dir))

    def test_grader_fs_root_is_closed_to_the_student(self):
        # Le PARENT d'abord fermé à l'UID étudiant (0710 root:<gid du noteur>) : stat(2) et
        # statfs(2) n'exigent que la traversée des parents, et une racine en 0710 sous `/`
        # laissait le code soumis lire les blocs et inodes libres du noteur (statfs).
        with unittest.mock.patch.object(supervisor, "set_owner_mode") as owner:
            supervisor.grader_fs_ready()
        self.assertEqual(
            [unittest.mock.call(os.path.dirname(self.fs), 0, supervisor.grader_uid(), 0o710, 0o710),
             unittest.mock.call(self.fs, 0, supervisor.grader_uid(), 0o710, 0o710)],
            owner.call_args_list)
        # Sans le montage (tests hors conteneur), rien à faire.
        with unittest.mock.patch.object(supervisor, "GRADER_PRIVATE",
                                        os.path.join(self.fs, "absent")), \
                unittest.mock.patch.object(supervisor, "set_owner_mode") as owner:
            supervisor.grader_fs_ready()
        owner.assert_not_called()

    def test_grader_build_env_keeps_temporaries_and_caches_on_the_grader_fs(self):
        with tempfile.TemporaryDirectory() as case_dir:
            env = supervisor.grader_build_env(case_dir, supervisor.base_env(case_dir))
            private = supervisor.grader_private_path(case_dir)
            for key in ("HOME", "TMPDIR", "CARGO_TARGET_DIR"):
                self.assertEqual(private, os.path.dirname(env[key]), key)
            for key in ("GOCACHE", "GOPATH"):
                self.assertEqual(self.fs, os.path.dirname(env[key]), key)
            # Ils existent : un TMPDIR absent renvoyait gcc vers /tmp, que le code soumis voit.
            self.assertTrue(os.path.isdir(env["HOME"]))
            self.assertTrue(os.path.isdir(env["TMPDIR"]))
            self.assertEqual([], os.listdir(case_dir))
            # Le reste de l'environnement est celui de base (PATH, LANG, CGO_ENABLED…).
            self.assertEqual("0", env["CGO_ENABLED"])

    def test_case_cleanup_removes_the_private_dir(self):
        with tempfile.TemporaryDirectory() as box:
            case_dir = os.path.join(box, "jeton")
            os.makedirs(case_dir)
            private = supervisor.grader_private_dir(case_dir)
            with open(os.path.join(private, "noteur_bin"), "w", encoding="utf-8") as f:
                f.write("x")
            with unittest.mock.patch.multiple(supervisor, kill_student_survivors=lambda: None,
                                              purge_shared_dirs=lambda: None,
                                              case_dir_of=lambda index: case_dir):
                supervisor.after_case_cleanup("c", {"index": 0})
            self.assertFalse(os.path.exists(private))
            self.assertFalse(os.path.exists(case_dir))

    def test_reserved_name_probe_lives_in_the_private_dir_and_is_removed(self):
        # La sonde n'existe que si le harnais nomme une fonction soumise — jamais pour un
        # canari. Elle tourne dans le dossier privé du noteur, avec son environnement : ni le
        # dossier du cas ni /box n'en reçoivent rien.
        seen = []

        def fake_run(cmd, cwd, env, timeout_s, out_path, err_path, *rest, **kwargs):
            seen.append((cmd[-1], out_path, err_path, cwd, env["TMPDIR"], env["HOME"]))
            self.assertTrue(os.path.isfile(cmd[-1]))
            for path in (out_path, err_path):
                with open(path, "w", encoding="utf-8") as f:
                    f.write("x")
            return 1, False

        with tempfile.TemporaryDirectory() as case_dir:
            private = supervisor.grader_private_path(case_dir)
            with unittest.mock.patch.object(supervisor, "run_proc", fake_run):
                self.assertEqual(["valeur"], supervisor.c_reserved_names(
                    ["valeur"], "gcc", "-std=gnu17", case_dir, supervisor.base_env(case_dir)))
            self.assertTrue(seen)
            for probe, out_path, err_path, cwd, tmp, home in seen:
                for path in (probe, out_path, err_path, tmp, home):
                    self.assertEqual(private, os.path.dirname(path))
                self.assertEqual(private, cwd)
            self.assertEqual(["home_build", "tmp_build"], sorted(os.listdir(private)))
            self.assertEqual([], os.listdir(case_dir))
            # Aucun nom à sonder (cas d'un canari) : rien n'est créé.
            with tempfile.TemporaryDirectory() as other:
                self.assertEqual([], supervisor.c_reserved_names([], "gcc", "-std=gnu17", other, {}))
                self.assertEqual([], os.listdir(other))
                self.assertFalse(os.path.exists(supervisor.grader_private_path(other)))

    def test_main_closes_the_grader_fs_before_the_cases(self):
        source = inspect.getsource(supervisor.main)
        self.assertLess(source.index("grader_fs_ready()"), source.index("for case in order:"))

    def test_grader_fs_is_mounted_under_a_closed_parent(self):
        # La valeur du CONTENEUR (le module de test la détourne vers un dossier temporaire) :
        # monté directement sous `/`, que tout le monde traverse, le tmpfs restait sondable par
        # statfs/stat. Son parent est celui que grader_fs_ready ferme, et que les images
        # livrent en root 0700 (Dockerfiles) ; miroir Java : DockerSandbox.GRADER_FS.
        [mounted] = re.findall(r'^GRADER_PRIVATE = "([^"]+)"$', inspect.getsource(supervisor),
                               re.M)
        self.assertEqual("/opt/moodit/prive/noteur", mounted)
        with unittest.mock.patch.object(supervisor, "GRADER_PRIVATE", mounted):
            self.assertEqual("/opt/moodit/prive", supervisor.grader_fs_parent().replace("\\", "/"))
        self.assertNotEqual("/", os.path.dirname(mounted))

    def test_private_dir_exists_before_the_runner_for_canaries_and_real_cases(self):
        # Créé au MÊME point pour tous les cas : la sonde des noms réservés C/C++ (cas réels
        # seulement) le créait AVANT le chantier du code soumis, la compilation du noteur APRÈS
        # pour un canari — un ordre lisible dans les dates (mtime de la racine du tmpfs du
        # noteur contre ctime de etu_build).
        seen = {}

        def runner(case_dir, env, timeout_s, case_index):
            seen[case_index] = (os.path.isdir(supervisor.grader_private_path(case_dir)),
                                os.listdir(supervisor.grader_private_path(case_dir)))
            return supervisor.CaseOutcome(False, "faux", ran=True), None

        with tempfile.TemporaryDirectory() as box:
            with unittest.mock.patch.object(supervisor, "BOX", box), \
                    unittest.mock.patch.dict(supervisor.RUNNERS, {"essai": runner}):
                for case in ({"index": 0}, {"index": 1, "canary": "pass"},
                             {"index": 2, "canary": "fail"}):
                    supervisor.execute_case("essai", case, 5)
        self.assertEqual({0: (True, []), 1: (True, []), 2: (True, [])}, seen)
        source = inspect.getsource(supervisor.execute_case)
        self.assertLess(source.index("grader_private_dir(case_dir)"), source.index("runner(case_dir"))


class GraderFsSaturationTest(unittest.TestCase):
    """Saturation du tmpfs du NOTEUR (GRADER_PRIVATE) : seuls root et le noteur y écrivent,
    jamais l'UID étudiant. Un ENOSPC/EDQUOT y est une panne de PLATEFORME — cas interrompu,
    non noté, détail neutre —, et non « Espace de travail saturé : le code écrit trop de
    fichiers », cause « espace » imputée à l'étudiant."""

    def setUp(self):
        self.fs = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.fs, ignore_errors=True)
        patcher = unittest.mock.patch.object(supervisor, "GRADER_PRIVATE", self.fs)
        patcher.start()
        self.addCleanup(patcher.stop)
        # La vraie fonction (cf. setUpModule) : ces tests simulent statvfs eux-mêmes.
        real = unittest.mock.patch.object(supervisor, "grader_fs_exhausted",
                                          _REAL_GRADER_FS_EXHAUSTED)
        real.start()
        self.addCleanup(real.stop)
        saved_state, saved_events = supervisor.EXIT_STATE, list(supervisor.EVENTS)
        self.addCleanup(setattr, supervisor, "EXIT_STATE", saved_state)
        self.addCleanup(lambda: supervisor.EVENTS.__setitem__(slice(None), saved_events))
        supervisor.EXIT_STATE = supervisor.ExitState(7)

    def full(self, path=None):
        return OSError(errno.ENOSPC, "No space left on device", path)

    def test_on_grader_fs(self):
        self.assertTrue(supervisor.on_grader_fs(self.fs))
        self.assertTrue(supervisor.on_grader_fs(os.path.join(self.fs, "cas", "grader.err")))
        self.assertFalse(supervisor.on_grader_fs(self.fs + "x"))            # voisin homonyme
        self.assertFalse(supervisor.on_grader_fs(os.path.join("box", "cases", "student.err")))
        self.assertFalse(supervisor.on_grader_fs(None))
        self.assertFalse(supervisor.on_grader_fs(3))                        # descripteur

    def test_grader_fs_full_needs_a_saturation_on_the_grader_fs(self):
        inside = os.path.join(self.fs, "cas", "cc.err")
        self.assertTrue(supervisor.grader_fs_full(self.full(inside)))
        self.assertTrue(supervisor.grader_fs_full(self.full(), inside))     # chemin donné à part
        if hasattr(errno, "EDQUOT"):
            self.assertTrue(supervisor.grader_fs_full(OSError(errno.EDQUOT, "quota", inside)))
        self.assertFalse(supervisor.grader_fs_full(self.full("/box/cases/x/student.err")))
        self.assertFalse(supervisor.grader_fs_full(OSError(errno.EACCES, "refus", inside)))
        self.assertFalse(supervisor.grader_fs_full(self.full()))            # chemin inconnu
        self.assertFalse(supervisor.grader_fs_full(ValueError("fermé"), inside))

    @staticmethod
    def full_file(fail_on="write"):
        """os.fdopen simulé : un fichier dont l'ÉCRITURE (ou la fermeture, qui vide le tampon)
        échoue en ENOSPC SANS chemin — comme sur un tmpfs plein, où l'open réussit (vérifié :
        filename=None). Le descripteur ouvert par write_private est bien fermé."""
        class FullFile:
            def __init__(self, fd, *args, **kwargs):
                self.fd = fd

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                os.close(self.fd)
                if fail_on == "close" and exc[0] is None:
                    raise OSError(errno.ENOSPC, "No space left on device")
                return False

            def write(self, text):
                if fail_on == "write":
                    raise OSError(errno.ENOSPC, "No space left on device")
                return len(text)

        return FullFile

    def write_private_error(self, fpath, fail_on="write"):
        with unittest.mock.patch.object(supervisor.os, "fdopen", self.full_file(fail_on)):
            with self.assertRaises(OSError) as raised:
                supervisor.write_private(fpath, "int main(void) { return 0; }\n")
        return raised.exception

    def test_exception_on_the_grader_fs_interrupts_the_case(self):
        # write_private d'une source du noteur sur son tmpfs plein : c'est l'ÉCRITURE qui
        # échoue, et son OSError n'a pas de chemin — elle remontait en « environnement »
        # (« espace de travail épuisé ou modifié par le code soumis », un 0 imputé). Relevée
        # avec le chemin, elle est reconnue : cas interrompu.
        os.makedirs(os.path.join(self.fs, "cas"))
        source = os.path.join(self.fs, "cas", "noteur.c")
        for fail_on in ("write", "close"):
            error = self.write_private_error(source, fail_on)
            self.assertEqual(errno.ENOSPC, error.errno)
            self.assertEqual(source, error.filename)
            self.assertIsNone(error.__cause__.filename)     # l'erreur d'origine, sans chemin
            self.assertEqual("interrompu", supervisor.exception_cause(error))
        # Même échec sur un fichier hors du tmpfs du noteur : l'environnement, comme avant.
        with tempfile.TemporaryDirectory() as box:
            error = self.write_private_error(os.path.join(box, "x.c"))
            self.assertEqual("environnement", supervisor.exception_cause(error))
        # L'ouverture (os.open, hors du try) lève déjà avec son chemin : rien à relever.
        missing = os.path.join(self.fs, "absent", "noteur.c")
        with self.assertRaises(OSError) as raised:
            supervisor.write_private(missing, "x")
        self.assertEqual(missing, raised.exception.filename)
        self.assertIsNone(raised.exception.__cause__)
        # Une OSError de l'ÉCRITURE qui porte déjà un chemin n'est pas réécrite : relevée telle
        # quelle, sans chaînage (branche `e.filename is not None` de write_private).
        class PathedFile:
            def __init__(self, fd, *args, **kwargs):
                self.fd = fd

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                os.close(self.fd)
                return False

            def write(self, text):
                raise OSError(errno.EACCES, "Permission denied", "autre")

        with unittest.mock.patch.object(supervisor.os, "fdopen", PathedFile):
            with self.assertRaises(OSError) as raised:
                supervisor.write_private(source, "x")
        self.assertEqual("autre", raised.exception.filename)
        self.assertEqual(errno.EACCES, raised.exception.errno)
        self.assertIsNone(raised.exception.__cause__)
        self.assertEqual("interrompu", supervisor.exception_cause(
            self.full(os.path.join(self.fs, "cas", "noteur.c"))))
        self.assertEqual("environnement", supervisor.exception_cause(
            self.full(os.path.join("box", "x"))))

    def test_grader_build_diagnostic_of_a_full_fs(self):
        # Lignes RELEVÉES dans les images, tmpfs de sortie et TMPDIR pleins (octets, inodes).
        measured = [
            "a.c:1:1: fatal error: error closing /t/cc2nL6dK.s: No space left on device",
            "Cannot create temporary file in /t/: No space left on device",
            "  = note: /usr/bin/ld: final link failed: No space left on device",
            "rustc-LLVM ERROR: IO failure on output stream: No space left on device",
            'error: couldn\'t create a temp dir: No space left on device (os error 28) at path '
            '"/t/rmetaLBAkkX"',
            "go: creating work dir: mkdir /t/go-build4005580816: no space left on device",
            "compile: writing output: write $WORK/b023/_pkg_.a: no space left on device",
            "A.java:1: error: error while writing A: No space left on device",
            "error CS0016: Could not write to file `a'. Disk full. Path /t/a.exe",
            "cc1: error: /t/x.o: Disk quota exceeded",
            "write /t/x: disk quota exceeded",
        ]
        for line in measured:
            self.assertTrue(supervisor.GRADER_BUILD_FULL.search("en-tête\n" + line + "\nfin"),
                            line)
        # Un vrai diagnostic n'en est pas un ; ni un identifiant (le code soumis n'entre dans
        # la source du noteur que par des \w+) ; ni la phrase hors de sa place.
        for line in ["noteur.c:3:5: error: 'moitie' undeclared",
                     "noteur.go:4:2: undefined: No_space_left_on_device",
                     "error: No space left on device is not a type",
                     "No space left on device",
                     "warning CS0618: `Disk full. Path x' is obsolete",
                     "error CS0016: Could not write to file `a'. Disk full."]:
            self.assertIsNone(supervisor.GRADER_BUILD_FULL.search(line), line)

    @staticmethod
    def statvfs(free_bytes=100 * 1024 * 1024, free_inodes=3000):
        return types.SimpleNamespace(f_bavail=free_bytes // 4096, f_frsize=4096,
                                     f_favail=free_inodes)

    def exhausted(self, **kwargs):
        with unittest.mock.patch.object(supervisor.os, "statvfs", create=True,
                                        return_value=self.statvfs(**kwargs)) as probe:
            result = supervisor.grader_fs_exhausted()
        probe.assert_called_once_with(self.fs)              # le tmpfs du NOTEUR, pas /box
        return result

    def test_grader_fs_exhausted_in_bytes_or_inodes(self):
        self.assertFalse(self.exhausted())
        self.assertTrue(self.exhausted(free_bytes=supervisor.GRADER_MIN_FREE_BYTES - 4096))
        self.assertFalse(self.exhausted(free_bytes=supervisor.GRADER_MIN_FREE_BYTES))
        self.assertTrue(self.exhausted(free_inodes=supervisor.GRADER_MIN_FREE_INODES - 1))
        self.assertFalse(self.exhausted(free_inodes=supervisor.GRADER_MIN_FREE_INODES))
        # Seuils loin de ce que laisse un échec ordinaire (≥ ~70 Mo, ~2 900 inodes sur le plus
        # petit tmpfs : 128 Mo, 4 096 inodes, moins le cache Go à froid) et au-dessus de ce
        # qu'une compilation du noteur demande (rustc ~4 Mo ; go build à froid, 1 059 inodes,
        # ne tient de toute façon pas dans GRADER_MIN_FREE_INODES).
        self.assertLessEqual(supervisor.GRADER_MIN_FREE_BYTES, 16 * 1024 * 1024)
        self.assertGreaterEqual(supervisor.GRADER_MIN_FREE_BYTES, 4 * 1024 * 1024)
        self.assertLess(supervisor.GRADER_MIN_FREE_INODES, 4096 - 1060)
        # statvfs refusé, ou absent (Windows) : rien à conclure.
        with unittest.mock.patch.object(supervisor.os, "statvfs", create=True,
                                        side_effect=OSError(errno.ENOENT, "absent")):
            self.assertFalse(supervisor.grader_fs_exhausted())
        with unittest.mock.patch.object(supervisor, "os", types.SimpleNamespace()):
            self.assertFalse(supervisor.grader_fs_exhausted())

    def build_failure(self, diagnostic, expired=False, code=1, **statvfs):
        with unittest.mock.patch.object(supervisor.os, "statvfs", create=True,
                                        return_value=self.statvfs(**statvfs)):
            return supervisor.grader_build_failure(expired, code, "contre le code soumis",
                                                   diagnostic)

    def test_grader_build_failure_on_a_full_grader_fs(self):
        # Diagnostic de saturation (passagère : le compilateur a retiré ses fichiers, le tmpfs
        # a de nouveau de la place) → saturation notée, message inchangé.
        detail = self.build_failure("a.c:1:1: fatal error: error closing /x/cc.s: "
                                    "No space left on device")
        self.assertTrue(detail.startswith(supervisor.HARNESS_BUILD_ERROR))
        self.assertTrue(supervisor.EXIT_STATE.grader_lost)
        self.assertEqual("noteur_sature", supervisor.EVENTS[-1]["type"])
        self.assertEqual(7, supervisor.EVENTS[-1]["case"])
        # Diagnostic quelconque mais tmpfs qui RESTE plein (cache Go : `go build` rend alors
        # « package fmt is not in std », mesuré) → saturation notée aussi.
        supervisor.EXIT_STATE = supervisor.ExitState(8)
        self.build_failure("a.go:2:8: package fmt is not in std (/usr/local/go/src/fmt)",
                           free_bytes=0)
        self.assertTrue(supervisor.EXIT_STATE.grader_lost)
        supervisor.EXIT_STATE = supervisor.ExitState(9)
        self.build_failure("x", free_inodes=0)
        self.assertTrue(supervisor.EXIT_STATE.grader_lost)
        # Vrai diagnostic du harnais, tmpfs sain : une note, comme avant.
        supervisor.EXIT_STATE = supervisor.ExitState(10)
        events = len(supervisor.EVENTS)
        detail = self.build_failure("noteur.c:3:5: error: 'moitie' undeclared")
        self.assertFalse(supervisor.EXIT_STATE.grader_lost)
        self.assertEqual(events, len(supervisor.EVENTS))
        self.assertIn("moitie", detail)
        # Expirée ou tuée : déjà « interrompu » (platform_aborted), pas d'événement de plus.
        for expired, code in ((True, None), (False, -9)):
            supervisor.EXIT_STATE = supervisor.ExitState(11)
            detail = self.build_failure("No space left on device", expired, code, free_bytes=0)
            self.assertTrue(supervisor.platform_aborted(detail))
            self.assertFalse(supervisor.EXIT_STATE.grader_lost)

    def test_execute_case_interrupts_a_harness_build_failed_for_space(self):
        def runner(case_dir, env, timeout_s, case_index):
            return None, supervisor.grader_build_failure(
                False, 1, "contre le code soumis",
                "  = note: /usr/bin/ld: final link failed: No space left on device")

        with tempfile.TemporaryDirectory() as box:
            with unittest.mock.patch.object(supervisor, "BOX", box), \
                    unittest.mock.patch.dict(supervisor.RUNNERS, {"essai": runner}):
                outcome, _ = supervisor.execute_case("essai", {"index": 4}, 5)
        self.assertFalse(outcome.passed)
        self.assertEqual("interrompu", outcome.cause)   # et non un 0 « Le harnais ne compile pas »
        self.assertEqual(supervisor.GRADER_FS_FULL_DETAIL, outcome.detail)
        self.assertTrue(outcome.skipped)
        self.assertTrue(supervisor.job_incomplete("ok", [outcome]))

    def test_reserved_name_probe_failed_for_space_interrupts(self):
        # Sonde refusée parce que le tmpfs du noteur est plein : elle ne dit rien du nom. Lue
        # comme « ne compile pas », elle refusait un nom innocent (« nom réservé »).
        directory = os.path.join(self.fs, "case_0")
        os.makedirs(directory)

        def full_probe(cmd, cwd, env, timeout_s, out_path, err_path, *rest, **kwargs):
            with open(err_path, "w", encoding="utf-8") as f:
                f.write("sonde.c:1:1: fatal error: error closing /x/cc.s: No space left on device\n")
            return 1, False

        with unittest.mock.patch.object(supervisor, "run_proc", full_probe), \
                unittest.mock.patch.object(supervisor, "grader_private_dir",
                                           lambda d: directory), \
                unittest.mock.patch.object(supervisor, "grader_build_env", lambda d, e: {}):
            with self.assertRaises(supervisor.ToolAborted) as raised:
                supervisor.c_reserved_names(["valeur"], "gcc", "-std=c17", directory, {})
        self.assertTrue(supervisor.platform_aborted(raised.exception.args[0]))
        self.assertTrue(supervisor.EXIT_STATE.grader_lost)
        self.assertEqual("noteur_sature", supervisor.EVENTS[-1]["type"])

    def test_expired_probe_with_submitted_headers_counts_names_as_taken(self):
        # Sonde AVEC les en-têtes soumis (student=True) : le code soumis la fait durer à volonté
        # (64 en-têtes, aides en conflit) — ses noms comptent comme occupés, pas une panne.
        directory = os.path.join(self.fs, "case_0")
        os.makedirs(directory)

        def slow_probe(cmd, cwd, env, timeout_s, out_path, err_path, *rest, **kwargs):
            open(err_path, "w").close()
            return None, True

        with unittest.mock.patch.object(supervisor, "run_proc", slow_probe), \
                unittest.mock.patch.object(supervisor, "grader_private_dir",
                                           lambda d: directory), \
                unittest.mock.patch.object(supervisor, "grader_build_env", lambda d, e: {}):
            self.assertEqual(["aide", "clock"], sorted(supervisor.c_reserved_names(
                ["aide", "clock"], "g++", "-std=c++20", directory, {}, student=True)))
            with self.assertRaises(supervisor.ToolAborted):
                supervisor.c_reserved_names(["aide"], "g++", "-std=c++20", directory, {})

    def test_harness_output_at_cap_says_the_harness_wrote_too_much(self):
        # grader.err au plafond FSIZE_LIMIT : c'est le HARNAIS qui a trop écrit (perte, cause
        # inchangée) ; le détail ne doit pas accuser le code soumis.
        err_path = os.path.join(self.fs, "grader.err")
        with open(err_path, "wb") as f:
            f.truncate(supervisor.FSIZE_LIMIT)

        def runner(case_dir, env, timeout_s, case_index):
            supervisor.note_grader_output_lost(0, False, err_path)
            return supervisor.CaseOutcome(False, "Le harnais a renvoyé faux", ran=True), None

        with tempfile.TemporaryDirectory() as box:
            with unittest.mock.patch.object(supervisor, "BOX", box), \
                    unittest.mock.patch.dict(supervisor.RUNNERS, {"essai": runner}):
                outcome, _ = supervisor.execute_case("essai", {"index": 4}, 5)
        self.assertEqual(supervisor.GRADER_ERR_CAPPED_DETAIL, outcome.detail)
        self.assertNotIn("code écrit", outcome.detail)
        self.assertIn("harnais", outcome.detail)
        self.assertTrue(outcome.skipped)
        self.assertEqual("revoir", outcome.cause)       # #116 : verdict perdu → à revoir, pas 0
        self.assertEqual("espace_sature", supervisor.EVENTS[-1]["type"])

        # Noteur SORTI EN 1 (Rust : `eprintln!` panique sur EFBIG ; C# : IOException) avec
        # grader.err au plafond : même détail, et jamais un « réussi » (fail-closed).
        def failing_runner(case_dir, env, timeout_s, case_index):
            supervisor.note_grader_output_lost(1, False, err_path)
            return supervisor.CaseOutcome(False, "Le harnais a renvoyé faux", ran=True), None

        with tempfile.TemporaryDirectory() as box:
            with unittest.mock.patch.object(supervisor, "BOX", box), \
                    unittest.mock.patch.dict(supervisor.RUNNERS, {"essai": failing_runner}):
                outcome, _ = supervisor.execute_case("essai", {"index": 6}, 5)
        self.assertFalse(outcome.passed)
        self.assertEqual(supervisor.GRADER_ERR_CAPPED_DETAIL, outcome.detail)
        self.assertTrue(outcome.skipped)
        self.assertEqual("revoir", outcome.cause)       # comme au code 0 : à revoir (#116)

        # Perte sur /box (sorties du code soumis) : le détail d'avant.
        def box_runner(case_dir, env, timeout_s, case_index):
            supervisor.EXIT_STATE.lost = True
            return supervisor.CaseOutcome(False, "Le harnais a renvoyé faux", ran=True), None

        with tempfile.TemporaryDirectory() as box:
            with unittest.mock.patch.object(supervisor, "BOX", box), \
                    unittest.mock.patch.dict(supervisor.RUNNERS, {"essai": box_runner}):
                outcome, _ = supervisor.execute_case("essai", {"index": 5}, 5)
        self.assertIn("le code écrit trop de fichiers", outcome.detail)

    def test_execute_case_interrupts_on_grader_fs_saturation(self):
        def runner(case_dir, env, timeout_s, case_index):
            supervisor.note_grader_fs_full(supervisor.EXIT_STATE, "essai")
            supervisor.EXIT_STATE.lost = True          # /box AUSSI saturé : la plateforme d'abord
            return supervisor.CaseOutcome(False, "Le harnais a renvoyé faux", ran=True), None

        with tempfile.TemporaryDirectory() as box:
            with unittest.mock.patch.object(supervisor, "BOX", box), \
                    unittest.mock.patch.dict(supervisor.RUNNERS, {"essai": runner}):
                outcome, _ = supervisor.execute_case("essai", {"index": 4}, 5)
        self.assertFalse(outcome.passed)
        self.assertEqual("interrompu", outcome.cause)
        self.assertTrue(outcome.skipped)                # jamais une accusation (canary_verdict)
        self.assertTrue(supervisor.inconclusive(outcome))
        self.assertEqual(supervisor.GRADER_FS_FULL_DETAIL, outcome.detail)
        self.assertNotIn("code écrit", outcome.detail)
        # Non noté : le job est « incomplet », la tentative à reprendre.
        self.assertTrue(supervisor.job_incomplete("ok", [outcome]))
        self.assertEqual("noteur_sature", supervisor.EVENTS[-1]["type"])
        self.assertEqual(4, supervisor.EVENTS[-1]["case"])

    def test_green_case_is_left_alone(self):
        def runner(case_dir, env, timeout_s, case_index):
            supervisor.note_grader_fs_full(supervisor.EXIT_STATE, "essai")
            return supervisor.CaseOutcome(True, None, ran=True), None

        with tempfile.TemporaryDirectory() as box:
            with unittest.mock.patch.object(supervisor, "BOX", box), \
                    unittest.mock.patch.dict(supervisor.RUNNERS, {"essai": runner}):
                outcome, _ = supervisor.execute_case("essai", {"index": 4}, 5)
        self.assertTrue(outcome.passed)
        self.assertIsNone(outcome.cause)
        self.assertFalse(outcome.skipped)

    def test_run_proc_open_failure_on_the_grader_fs(self):
        outputs = (os.path.join(self.fs, "cc.out"), os.path.join(self.fs, "cc.err"))

        def refuse(path):
            raise self.full(path)

        with unittest.mock.patch.object(supervisor, "open_output", refuse):
            self.assertEqual((None, False), supervisor.run_proc(
                ["true"], self.fs, {}, 5, *outputs, None))
        self.assertTrue(supervisor.EXIT_STATE.grader_lost)
        self.assertFalse(supervisor.EXIT_STATE.lost)
        self.assertEqual("noteur_sature", supervisor.EVENTS[-1]["type"])
        # Sur /box (sorties d'un outil du cas) : perte imputable, comme avant.
        supervisor.EXIT_STATE = supervisor.ExitState(8)
        with tempfile.TemporaryDirectory() as box:
            with unittest.mock.patch.object(supervisor, "open_output", refuse):
                supervisor.run_proc(["true"], box, {}, 5, os.path.join(box, "a.out"),
                                    os.path.join(box, "a.err"), None)
        self.assertTrue(supervisor.EXIT_STATE.lost)
        self.assertFalse(supervisor.EXIT_STATE.grader_lost)
        self.assertEqual("espace_sature", supervisor.EVENTS[-1]["type"])

    def test_pump_write_failure_on_the_grader_fs(self):
        class Full(io.BytesIO):
            def write(self, data):
                raise OSError(errno.ENOSPC, "No space left on device")

        chunks = [b"diagnostic\n"]

        class Source:
            def read(self, _n):
                return chunks.pop(0) if chunks else b""

        state = supervisor.ExitState(9)
        supervisor.drain_pipe(Source(), Full(), state=state, grader_fs=True)
        self.assertTrue(state.grader_lost)
        self.assertFalse(state.lost)
        # Même erreur sur un fichier de /box : perte imputable.
        chunks.append(b"diagnostic\n")
        state = supervisor.ExitState(10)
        supervisor.drain_pipe(Source(), Full(), state=state)
        self.assertTrue(state.lost)
        self.assertFalse(state.grader_lost)

    def test_run_pair_grader_err_open_failure(self):
        g_err = os.path.join(self.fs, "grader.err")

        def refuse(path):
            raise self.full(path)

        with tempfile.TemporaryDirectory() as box, \
                unittest.mock.patch.object(supervisor, "open_output", refuse):
            self.assertEqual((None, False, "", ""), supervisor.run_pair(
                ["true"], ["true"], box, {}, {}, 5, g_err, os.path.join(box, "student.err")))
        self.assertTrue(supervisor.EXIT_STATE.grader_lost)
        self.assertFalse(supervisor.EXIT_STATE.lost)
        self.assertEqual("noteur_sature", supervisor.EVENTS[-1]["type"])

    def test_main_reports_a_grader_fs_exception_as_interrupted(self):
        # Une OSError de saturation du tmpfs du noteur qui remonte du cas, produite comme sur
        # le vrai chemin : le VRAI write_private, dont l'écriture échoue sans chemin (os.fdopen
        # simulé, cf. full_file) → cas interrompu, job « incomplet », détail neutre.
        cases = [{"index": 0, "name": "a"}, {"index": 1, "canary": "pass"},
                 {"index": 2, "canary": "fail"}]
        case_dir = os.path.join(self.fs, "cas")
        os.makedirs(case_dir)
        full_file = self.full_file()

        def execute(language, case, timeout_s):
            if case["index"] == 0:
                with unittest.mock.patch.object(supervisor.os, "fdopen", full_file):
                    supervisor.write_private(os.path.join(case_dir, "noteur.c"), "int x;\n")
            return supervisor.CaseOutcome(case.get("canary") == "pass", None, ran=True), 5

        out = io.StringIO()
        self.addCleanup(supervisor.TOKENS.clear)
        with tempfile.TemporaryDirectory() as box:
            with open(os.path.join(box, "job.json"), "w", encoding="utf-8") as f:
                json.dump({"language": "c", "timeout_ms": 1000, "cases": cases}, f)
            patches = {"BOX": box, "randomize_student_uid": lambda: None,
                       "wait_for_files": lambda: True, "student_filter_available": lambda: True,
                       "announce_submitted_code_stage": lambda: None,
                       "grader_fs_ready": lambda: None, "hide_case_dirs": lambda cs: None,
                       "substitute_placeholders": lambda d, m: None,
                       "lock_src_dir": lambda d: None, "box_exhausted": lambda: False,
                       "execute_case": execute, "after_case_cleanup": lambda lang, c: None}
            with contextlib.redirect_stdout(out),                     unittest.mock.patch.multiple(supervisor, **patches),                     unittest.mock.patch.object(supervisor.os, "chown", lambda *a, **k: None,
                                               create=True):
                supervisor.main()
        reply = json.loads(out.getvalue().strip().splitlines()[-1])
        [result] = reply["results"]
        self.assertFalse(result["passed"])
        self.assertEqual(supervisor.GRADER_FS_FULL_DETAIL, result["detail"])
        self.assertTrue(reply["incomplet"])
        self.assertEqual("ok", reply["canaries"])
        self.assertIn("noteur_sature", [e["type"] for e in reply["events"]])


class MainRedactsTokensTest(unittest.TestCase):
    """Le détail rendu par main() passe par redact_tokens : un diagnostic qui cite le nonce
    (compilation du noteur, javac/rustc/gcc citant la ligne fautive) ne doit pas le rendre."""

    def test_details_returned_by_main_never_carry_a_nonce(self):
        cases = [{"index": 0, "name": "a"}, {"index": 1, "canary": "pass"},
                 {"index": 2, "canary": "fail"}]

        def execute(language, case, timeout_s):
            passed = case.get("canary") == "pass"
            return supervisor.CaseOutcome(passed, "fuite " + supervisor.TOKENS[case["index"]],
                                          ran=True), 5

        out = io.StringIO()
        self.addCleanup(supervisor.TOKENS.clear)
        self.addCleanup(supervisor.EVENTS.clear)
        with tempfile.TemporaryDirectory() as box:
            with open(os.path.join(box, "job.json"), "w", encoding="utf-8") as f:
                json.dump({"language": "c", "timeout_ms": 1000, "cases": cases}, f)
            patches = {"BOX": box, "randomize_student_uid": lambda: None,
                       "wait_for_files": lambda: True, "student_filter_available": lambda: True,
                       "announce_submitted_code_stage": lambda: None,
                       "grader_fs_ready": lambda: None,
                       "hide_case_dirs": lambda cs: None,
                       "substitute_placeholders": lambda d, m: None,
                       "lock_src_dir": lambda d: None, "box_exhausted": lambda: False,
                       "execute_case": execute, "after_case_cleanup": lambda lang, c: None}
            with contextlib.redirect_stdout(out), unittest.mock.patch.multiple(supervisor, **patches), \
                    unittest.mock.patch.object(supervisor.os, "chown", lambda *a, **k: None,
                                               create=True):
                supervisor.main()
        reply = json.loads(out.getvalue().strip().splitlines()[-1])
        self.assertEqual("ok", reply["canaries"])
        [result] = reply["results"]
        self.assertFalse(result["passed"])
        self.assertTrue(result["detail"].startswith("fuite "), result)
        token = supervisor.TOKENS[0]
        self.assertRegex(token, r"^\d{13}$")
        self.assertNotIn(token, result["detail"])
        self.assertNotIn(token, out.getvalue())


class SharedDirsPurgeTest(unittest.TestCase):
    """/dev/mqueue, inscriptible par l'étudiant (inventaire CI), est vidé entre deux cas comme
    /tmp et /dev/shm : une file POSIX créée au cas N survivait au cas N+1."""

    def test_mqueue_is_purged_with_tmp_and_shm(self):
        listing = {"/tmp": ["a"], "/dev/shm": ["b"], "/dev/mqueue": ["q0", "q1"]}
        with unittest.mock.patch.object(supervisor.os, "listdir", side_effect=lambda d: listing[d]), \
                unittest.mock.patch.object(supervisor, "remove_trees") as removed:
            supervisor.purge_shared_dirs()
        self.assertEqual([os.path.join("/tmp", "a"), os.path.join("/dev/shm", "b"),
                          os.path.join("/dev/mqueue", "q0"), os.path.join("/dev/mqueue", "q1")],
                         removed.call_args[0][0])


class DrainPipeTruncationTest(unittest.TestCase):
    """drain_pipe : TÊTE coupée à la dernière fin de ligne, verrou de la tête, marqueur et
    compte d'octets, QUEUE conservée. Les pompes servent au mode exec (verdict encadré par
    nonce, en fin de sortie) et aux compilations ; le nonce de notation va sur grader.err,
    sans pompe. NONCE ci-dessous tient lieu de cette fin de sortie."""

    @staticmethod
    def drain(chunks, cap, tail_bytes):
        pending = list(chunks)

        class Source:
            def read(self, _n):
                return pending.pop(0) if pending else b""

        dst = io.BytesIO()
        supervisor.drain_pipe(Source(), dst, cap=cap, tail_bytes=tail_bytes)
        return dst.getvalue()

    def test_head_cut_at_last_newline_then_locked(self):
        # 23 octets : la tête s'arrête à « aaaa\n » (coupe à la fin de ligne, 5 octets < cap) ;
        # « cc\n » tiendrait encore sous le plafond mais la tête est VERROUILLÉE : il part dans
        # le compte, et la queue garde la fin de sortie (NONCE).
        out = self.drain([b"aaaa\nbbbb", b"cc\n", b"dddd\n", b"NONCE\n"], cap=8, tail_bytes=6)
        self.assertEqual("aaaa\n\n… (sortie tronquée au milieu : 23 octets)\nNONCE\n".encode(), out)

    def test_single_block_without_newline_leaves_an_empty_head(self):
        out = self.drain([b"abcdefghij"], cap=8, tail_bytes=6)
        self.assertEqual("\n… (sortie tronquée au milieu : 10 octets)\nefghij".encode(), out)

    def test_cap_reached_exactly_at_a_block_end_still_cuts_at_last_newline(self):
        # Le cas réel : un tube rend des blocs PLEINS et le plafond en est un multiple ; il est
        # atteint pile en fin de bloc (« b »), et le bloc qui le franchit n'apporte rien à la
        # tête. La ligne entamée (« bbbbb ») est retirée de la tête et passe dans la queue,
        # entière : le verdict qui la suit n'est pas scindé par le marqueur.
        out = self.drain([b"aa\nbbbb", b"b", b"NONCE\n"], cap=8, tail_bytes=16)
        self.assertEqual("aa\n\n… (sortie tronquée au milieu : 14 octets)\nbbbbbNONCE\n".encode(),
                         out)

    def test_real_pipe_blocks_keep_a_straddling_verdict_whole(self):
        # Mêmes proportions que la production (plafond = 4 blocs de lecture) : le verdict
        # commence avant le plafond et finit après ; il ressort ENTIER après le marqueur.
        verdict = b"<<VERDICT-OK>>\n"
        body = b"d" * 9 + b"\n"
        data = body * 25 + b"x" * 2 + verdict + b"fin\n"   # le plafond (256) tombe dans le verdict
        chunks = [data[i:i + 64] for i in range(0, len(data), 64)]
        out = self.drain(chunks, cap=256, tail_bytes=64)
        head, _, rest = out.partition("\n… ".encode())
        self.assertTrue(head.endswith(b"\n"), head[-20:])
        self.assertIn(b"xx" + verdict, rest)

    def test_line_longer_than_the_tail_is_not_retracted(self):
        # Une ligne plus longue que la queue n'y tiendrait pas : la retirer de la tête ne
        # sauverait rien ; la tête reste coupée en fin de bloc, comme avant.
        out = self.drain([b"a\nbbbbbb", b"c\n"], cap=8, tail_bytes=3)
        self.assertEqual("a\nbbbbbb\n… (sortie tronquée au milieu : 10 octets)\nc\n".encode(), out)

    def test_under_the_cap_is_copied_verbatim(self):
        self.assertEqual(b"ab\ncd\n", self.drain([b"ab\n", b"cd\n"], cap=8, tail_bytes=6))


class BoxInodesTest(unittest.TestCase):
    """/box épuisé en INODES (fichiers vides du cache Go de l'étudiant), octets intacts : le
    noteur Go du cas suivant échouait en ENOSPC, rendu « Le harnais ne compile pas »."""

    @staticmethod
    def exhausted(free_inodes, free_bytes=600 * 1024 * 1024):
        st = types.SimpleNamespace(f_bavail=free_bytes // 4096, f_frsize=4096,
                                   f_favail=free_inodes)
        with unittest.mock.patch.object(supervisor.os, "statvfs", return_value=st, create=True):
            return supervisor.box_exhausted()

    def test_few_inodes_is_exhausted_even_with_free_bytes(self):
        self.assertTrue(self.exhausted(764))                     # mesuré : ENOSPC du noteur Go
        self.assertTrue(self.exhausted(supervisor.BOX_MIN_FREE_INODES - 1))
        self.assertFalse(self.exhausted(supervisor.BOX_MIN_FREE_INODES))
        self.assertFalse(self.exhausted(32764))
        # Les octets comptent toujours.
        self.assertTrue(self.exhausted(32764, free_bytes=10 * 1024 * 1024))

    def test_threshold_covers_the_measured_go_grader(self):
        # Noteur Go à cache froid : pic de 1 059 inodes mesuré ; le seuil le couvre.
        self.assertGreater(supervisor.BOX_MIN_FREE_INODES, 1059)
        # 32 768 = DockerSandbox.BOX_INODES (nr_inodes de /box) ; que le seuil en reste une
        # petite part est vérifié côté Java contre la vraie constante
        # (DockerEvaluatorTest.java_mirrors_match_the_supervisor_constants).
        self.assertLess(supervisor.BOX_MIN_FREE_INODES, 32768 // 8)


class BoxRoomAfterStudentCompileTest(unittest.TestCase):
    """La compilation SOUMISE peut remplir /box (donnée statique géante, sans RLIMIT_FSIZE)
    après la garde d'avant-cas : le « no space left on device » du noteur passait pour « Le
    harnais ne compile pas ». Mesuré en Go : 234 Mo libres avant, 22 Mo après."""

    def test_every_compiled_runner_checks_between_the_two_compiles(self):
        cs = inspect.getsource(supervisor.run_csharp_rpc)
        self.assertLess(cs.index('"-main:MooditSrv.MooditServer"'), cs.index("require_box_room()"))
        self.assertLess(cs.index("require_box_room()"), cs.index('"-main:MooditGrader"'))
        for runner in (supervisor.run_rust_rpc, supervisor.run_c_rpc, supervisor.run_go_rpc):
            with self.subTest(runner=runner.__name__):
                source = runner_source(runner)
                self.assertRegex(source, r'if label == "harnais":\n\s*require_box_room\(\)')
                # La garde précède le lancement du noteur, dans le même tour de boucle.
                guard = source.index("require_box_room()")
                self.assertLess(guard, source.index("COMPILE_TIMEOUT_S, *outputs, preexec_c"))
                # Et la boucle compile le code soumis AVANT le noteur : tuple « code soumis »
                # (élément suivi d'une virgule) avant le tuple « harnais ». Inversés, la garde
                # tournerait avant la compilation qu'elle doit surveiller.
                self.assertLess(source.index('"code soumis",'), source.index('"harnais",'))
        java = inspect.getsource(supervisor.run_java_rpc)
        self.assertLess(java.index("compile_student("), java.index("require_box_room()"))
        self.assertLess(java.index("require_box_room()"), java.index('"-d", grader_classes'))

    def test_full_box_after_student_compile_is_space_not_harness(self):
        def runner(case_dir, env, timeout_s, case_index):
            supervisor.require_box_room()
            raise AssertionError("le noteur n'aurait pas dû être compilé")

        work = tempfile.mkdtemp()
        try:
            with unittest.mock.patch.object(supervisor, "BOX", work), \
                    unittest.mock.patch.object(supervisor, "box_exhausted", return_value=True), \
                    unittest.mock.patch.dict(supervisor.RUNNERS, {"essai": runner}):
                supervisor.EVENTS.clear()
                outcome, _ = supervisor.execute_case("essai", {"index": 0}, 5)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        self.assertFalse(outcome.passed)
        self.assertEqual("espace", outcome.cause)
        self.assertTrue(outcome.skipped)              # jamais une accusation (canary_verdict)
        self.assertFalse(outcome.harness_build)
        self.assertEqual(supervisor.BOX_FILLED_BY_COMPILE, outcome.detail)
        self.assertNotIn("harnais", outcome.detail)
        self.assertIn("espace_sature", [e["type"] for e in supervisor.EVENTS])
        with unittest.mock.patch.object(supervisor, "box_exhausted", return_value=False):
            supervisor.require_box_room()             # assez de place : rien


class CanaryTruthTableTest(unittest.TestCase):
    """ORACLE explicite de canary_verdict : pour chaque paire d'états (canari « pass », canari
    « fail ») parmi 9, le verdict attendu SANS cas réel vert puis AVEC un cas réel vert, vérifié
    sur 0 à 2 cas réels verts ou rouges. O = ok, I = incoherents, D = indetermines."""

    # États d'un canari : arguments de CaseOutcome.
    STATES = {
        "réussi": dict(passed=True, ran=True),
        "échoué": dict(passed=False, ran=True),
        "compilation échouée": dict(passed=False),
        "compilation non concluante": dict(passed=False, harness_build=True),
        "interrompu": dict(passed=False, cause="interrompu"),
        "expiré": dict(passed=False, ran=True, timed_out=True),
        "tué": dict(passed=False, ran=True, killed=True),
        "sauté": dict(passed=False, skipped=True),
        # Sauté APRÈS avoir tourné : sortie perdue (tmpfs saturé) ou noteur sorti en 0 sans
        # jeton (execute_case pose ran=True ET skipped=True). Pas jugé : comme « sauté ».
        "tourné puis sauté": dict(passed=False, ran=True, skipped=True),
    }
    # Ligne : canari « pass » ; colonne : canari « fail », dans l'ordre de STATES. Chaque
    # cellule : verdict sans cas réel vert, puis avec. Lecture :
    #  - règle 1 : la colonne « sans vert » ne contient jamais I ;
    #  - échec CONCLUANT contraire (« pass » échoué ou non compilé, « fail » réussi ou non
    #    compilé) + cas vert → I ;
    #  - règle 4 : O seulement si « pass » réussi et « fail » échoué, expiré ou tué ;
    #  - règle 3 : « pass » expiré ou tué n'accuse qu'avec un « fail » lui aussi expiré ou tué
    #    (gel sélectif) — pas si le « fail » a échoué de façon concluante, ni s'il n'a pas été
    #    jugé (compilation non concluante, interrompu, sauté avant ou après avoir tourné) :
    #    hôte chargé, jamais accusé ;
    #  - règle 2 et non imputables : compilation non concluante, interrompu, sauté → D.
    ORACLE = """
                  réussi échoué compil  compil? interr  expiré  tué     sauté   t.sauté
    réussi        DI     OO     DI      DD      DD      OO      OO      DD      DD
    échoué        DI     DI     DI      DI      DI      DI      DI      DI      DI
    compil        DI     DI     DI      DI      DI      DI      DI      DI      DI
    compil?       DI     DD     DI      DD      DD      DD      DD      DD      DD
    interr        DI     DD     DI      DD      DD      DD      DD      DD      DD
    expiré        DI     DD     DI      DD      DD      DI      DI      DD      DD
    tué           DI     DD     DI      DD      DD      DI      DI      DD      DD
    sauté         DI     DD     DI      DD      DD      DD      DD      DD      DD
    t.sauté       DI     DD     DI      DD      DD      DD      DD      DD      DD
    """
    VERDICTS = {"O": "ok", "I": "incoherents", "D": "indetermines"}

    @classmethod
    def expected(cls):
        rows = [line.split() for line in cls.ORACLE.strip().splitlines()[1:]]
        names = list(cls.STATES)
        table = {}
        for p, row in zip(names, rows):
            for f, cell in zip(names, row[1:]):
                table[(p, f)] = cell
        return table

    @staticmethod
    def outcome(state):
        state = dict(state)
        return supervisor.CaseOutcome(state.pop("passed"), None, **state)

    def test_oracle_covers_every_pair(self):
        table = self.expected()
        self.assertEqual(81, len(table))
        self.assertTrue(all(len(cell) == 2 and set(cell) <= set(self.VERDICTS)
                            for cell in table.values()))
        # Règle 1 lisible dans l'oracle lui-même : aucune accusation sans cas réel vert.
        self.assertNotIn("I", "".join(cell[0] for cell in table.values()))

    def test_exhaustive_truth_table(self):
        import itertools
        table = self.expected()
        reals = [()] + [(g,) for g in (True, False)] + list(itertools.product((True, False), repeat=2))
        checked = 0
        for (pass_state, fail_state), cell in table.items():
            for real in reals:
                with self.subTest(passe=pass_state, echoue=fail_state, reels=real):
                    supervisor.EVENTS.clear()
                    cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"}]
                    outcomes = {0: self.outcome(self.STATES[pass_state]),
                                1: self.outcome(self.STATES[fail_state])}
                    for k, green in enumerate(real):
                        cases.append({"index": 2 + k})
                        outcomes[2 + k] = supervisor.CaseOutcome(green, None, ran=True)
                    verdict = supervisor.canary_verdict(cases, outcomes)
                    self.assertEqual(self.VERDICTS[cell[1 if any(real) else 0]], verdict)
                    checked += 1
        self.assertEqual(9 * 9 * 7, checked)

    def test_slow_pass_canary_with_skipped_fail_is_not_an_accusation(self):
        # Hôte chargé : un cas réel vert, le canari « pass » expire, le « fail » saute faute de
        # budget. canary_reserve_seconds promet « indetermines », jamais une accusation.
        cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"}, {"index": 2}]
        outcomes = {0: supervisor.CaseOutcome(False, None, ran=True, timed_out=True),
                    1: supervisor.CaseOutcome(False, None, skipped=True, cause="budget"),
                    2: supervisor.CaseOutcome(True, None, ran=True)}
        self.assertEqual("indetermines", supervisor.canary_verdict(cases, outcomes))
        # Idem si le « fail » a tourné mais que sa sortie a été perdue (/box saturé).
        outcomes[1] = supervisor.CaseOutcome(False, None, ran=True, skipped=True)
        self.assertEqual("indetermines", supervisor.canary_verdict(cases, outcomes))


class Review246Test(unittest.TestCase):
    """Revue de la PR #246 : reponses Java/C# justes notees 0 ou fausses."""

    def test_java_anonymous_and_local_classes_are_not_nameable(self):
        self.assertTrue(supervisor.java_nameable_class("Solution"))
        self.assertTrue(supervisor.java_nameable_class("Solution$Rectangle"))
        self.assertFalse(supervisor.java_nameable_class("Solution$1"))
        self.assertFalse(supervisor.java_nameable_class("Solution$1Aide"))
        self.assertFalse(supervisor.java_nameable_class("Solution$1$Interne"))

    def test_java_anonymous_class_yields_no_stub(self):
        # Sortie javap d'un `new Comparator<Integer>() { ... }` dans une methode statique : le
        # constructeur sans parametre faisait passer la classe, et le bouchon `class 1 { ... }`
        # empechait le noteur de compiler -- reponse juste notee 0.
        javap = ("Compiled from \"Solution.java\"\n"
                 "final class Solution$1 implements java.util.Comparator<java.lang.Integer> {\n"
                 "  Solution$1();\n"
                 "  public int compare(java.lang.Integer, java.lang.Integer);\n"
                 "}\n")
        self.assertEqual(supervisor.java_api_model(javap, "Solution", "")[1], [])
        local = ("Compiled from \"Solution.java\"\n"
                 "class Solution$1Acc {\n"
                 "  int t;\n"
                 "  Solution$1Acc();\n"
                 "  int total();\n"
                 "}\n")
        self.assertEqual(supervisor.java_api_model(local, "Solution", "")[1], [])

    def test_rpc_name_carries_parameter_types(self):
        self.assertEqual(supervisor.rpc_name("f", ["int", "double"]), "f(int,double)")
        self.assertEqual(supervisor.rpc_name("f", []), "f()")


    def test_java_server_resolves_by_parameter_types(self):
        server = supervisor.java_server_source(["Solution"])
        # Les resolutions (statique, constructeur, instance, methode `default` d'interface)
        # passent par `signe`, plus aucune par la seule arite.
        self.assertEqual(server.count("signe(m.getParameterTypes(), appel, args.length)"), 3)
        self.assertIn("m.isDefault()", server)
        self.assertIn("signe(c.getParameterTypes(), appel, args.length)", server)
        self.assertNotIn("getParameterCount()", server)

class Review246bTest(unittest.TestCase):
    """Seconde revue de la PR #246 : faux verdicts sur du code juste, et masquage de java.lang."""

    NL = "\n"

    def test_rust_two_new_functions_get_distinct_arms(self):
        obj_list = [("Compteur", [("new", ["i32"])], [("i32", "plus", ["i32"])]),
                    ("Pile", [("new", [])], [("i32", "taille", [])])]
        stub = supervisor.rust_object_stub(obj_list)
        self.assertIn('"|new|Compteur::new"', stub)
        self.assertIn('"|new|Pile::new"', stub)
        _, branches = supervisor.rust_object_dispatch(obj_list)
        self.assertEqual(branches.count('"new|Compteur::new" =>'), 1)
        self.assertEqual(branches.count('"new|Pile::new" =>'), 1)
        self.assertNotIn('"new|new" =>', branches)
        # Avec capture de champs aussi : meme cle des deux cotes.
        fields = {"Compteur": [("v", "i32")], "Pile": [("n", "i32")]}
        stub = supervisor.rust_object_stub(obj_list, fields)
        _, branches = supervisor.rust_object_dispatch(obj_list, fields)
        for typ in ("Compteur", "Pile"):
            self.assertIn('"|new|%s::new"' % typ, stub)
            self.assertEqual(branches.count('"new|%s::new" =>' % typ), 1)

    def test_java_lang_types_match_the_jdk_25_of_the_image(self):
        # `Compiler` (retiré en JDK 21) et `StringTemplate` (retiré en 23) : une classe soumise
        # de ce nom, employée par le harnais, était refusée à tort (« … java.lang »).
        for name in ("Compiler", "StringTemplate", "StableValue"):   # StableValue : aperçu en 25
            self.assertNotIn(name, supervisor.JAVA_LANG_TYPES)
        self.assertEqual([], supervisor.java_shadowed_names(
            ["Solution", "Compiler"], "return new Compiler().compile(\"x\") == 1;"))
        for name in ("IO", "ScopedValue", "MatchException", "WrongThreadException", "Record"):
            self.assertIn(name, supervisor.JAVA_LANG_TYPES)
        # Relevé du JDK 25.0.5 de moodit-runner-java : 108 types publics de premier niveau, dont
        # StableValue (aperçu) : 107 retenus.
        self.assertEqual(107, len(supervisor.JAVA_LANG_TYPES))

    def test_java_class_shadowing_java_lang_used_by_harness(self):
        harness = "return new StringBuffer(\"abc\").reverse().toString().equals(Solution.inv(\"abc\"));"
        self.assertEqual(supervisor.java_shadowed_names(["Solution", "StringBuffer"], harness),
                         ["StringBuffer"])
        # Nom absent du harnais (ou seulement en commentaire / chaine) : rien a refuser.
        self.assertEqual(supervisor.java_shadowed_names(["Process"], "return Solution.f() == 1;"), [])
        self.assertEqual(supervisor.java_shadowed_names(
            ["Process"], "// Process\nreturn \"Process\".length() == 7;"), [])
        self.assertEqual(supervisor.java_shadowed_names(["Rectangle"], "new Rectangle(1, 2)"), [])

    def test_java_lang_named_helper_class_gets_no_stub(self):
        # Une `class Long` d'aide, que le harnais ne nomme pas : son bouchon masquait
        # java.lang.Long dans le runtime du noteur (`Long.toHexString`) — « Le harnais ne
        # compile pas » sur une réponse juste. Elle n'a plus de bouchon, ni les signatures qui
        # la citent ; les autres le gardent.
        javap = self.NL.join([
            'Compiled from "S.java"', "class Long {", "  Long(int);", "  int get();", "}",
            'Compiled from "S.java"', "class Rectangle {", "  Rectangle(int, int);", "  int aire();",
            "  Long enLong();", "}",
            'Compiled from "S.java"', "public class Solution {", "  public Solution();",
            "  static int doubler(int);", "}",
            'Compiled from "S.java"', "class Solution$Object {", "  Solution$Object();", "  int f();", "}",
            ""])
        harness = "// Long\nreturn Solution.doubler(2) == 4 && new Rectangle(1, 2).aire() == 2;"
        _, shapes, stubbed, _ = supervisor.java_api_model(javap, "Solution", harness)
        self.assertEqual(["Rectangle", "Solution"], sorted(s["name"] for s in shapes))
        self.assertEqual(["aire"], [m[1] for s in shapes if s["name"] == "Rectangle"
                                    for m in s["methods"]])
        self.assertNotIn("Long", stubbed)
        # Nommée par le harnais : le bouchon reste (et java_shadowed_names la refuse en amont).
        _, shapes, _, _ = supervisor.java_api_model(javap, "Solution", "return new Long(1).get() == 1;")
        self.assertIn("Long", [s["name"] for s in shapes])


    def test_java_server_names_java_lang_types_in_full(self):
        # Le serveur est compilé dans le paquet du code soumis : une `class Long` (ou String,
        # Object…) soumise masquait le type de java.lang, et le serveur ne compilait plus.
        source = supervisor.java_server_source(["Solution", "Long"])
        self.assertIn("public static void main(java.lang.String[] args)", source)
        self.assertIn("type == java.lang.Long.class", source)
        # Les noms des classes soumises restent des chaînes intactes, rien n'est qualifié deux fois.
        self.assertIn('new java.lang.String[] {"Solution", "Long"}', source)
        self.assertNotIn("java.lang.java.lang", source)
        # Plus AUCUN type de java.lang en nom simple dans le serveur généré.
        bare = supervisor.blank_code(source)
        for name in supervisor.JAVA_LANG_TYPES:
            self.assertIsNone(re.search(r"(?<![\w.$@])%s(?![\w$])" % name, bare), name)
        # Un nom déjà qualifié, un membre et une annotation ne sont pas touchés.
        self.assertEqual(supervisor.java_qualify_lang("java.lang.String a; x.Long; @Override Longue"),
                         "java.lang.String a; x.Long; @Override Longue")

    def test_rust_main_in_a_top_level_string_is_left_alone(self):
        """Un `fn main() {}` dans une chaîne de premier niveau n'est pas réécrit (repéré sur le
        texte blanchi) ; le vrai `main` l'est."""
        src = 'const R: &str = r#"\nfn main() {}\n"#;\nconst S: &str = "fn main()";\nfn main() { }\n'
        out = supervisor.rust_without_main(src)
        self.assertIn('r#"\nfn main() {}\n"#', out)
        self.assertIn('"fn main()"', out)
        self.assertIn("\nfn __moodit_student_main() { }", out)

    def test_rust_main_with_modifiers_is_renamed(self):
        # `pub fn main()` restait en place : deux `main` avec celui du serveur (E0428), et 0
        # sur une réponse juste.
        renamed = "fn __moodit_student_main()"
        for head in ("fn main()", "pub fn main()", "pub(crate) fn main()", "pub  fn main ( )",
                     "unsafe fn main()", "pub const fn main()", "    fn main()"):
            out = supervisor.rust_without_main("fn f() {}\n" + head + " { }\n")
            self.assertIn(renamed, out, head)
            self.assertNotRegex(out, r"fn\s+main\b", head)
        # Les modificateurs restent, le type de retour aussi.
        self.assertEqual(supervisor.rust_without_main("pub fn main() -> Result<(), String> {"),
                         "pub fn __moodit_student_main() -> Result<(), String> {")
        # Pas un `main` de premier niveau : un sous-module, un autre nom, un appel.
        for kept in ("mod outils {\n    pub fn main() {}\n}\n", "pub fn main_loop() {}\n",
                     "pub fn main(n: i32) {}\n", "fn f() { main(); }\n"):
            self.assertEqual(supervisor.rust_without_main(kept), kept)

    def test_rust_only_the_top_level_main_is_renamed(self):
        # Un `fn main()` nu de sous-module, d'impl ou de trait était renommé sans que ses appels
        # le soient : le code soumis ne compilait plus, 0 sur une réponse juste.
        for kept in ("mod outils {\n    fn main() -> i32 { 2 }\n    pub fn deux() -> i32 { main() }\n}\n",
                     "impl App for A {\n    fn main() -> i32 { 2 }\n}\n",
                     "trait App {\n    fn main() -> i32;\n}\n",
                     "mod a {\n    mod b {\n        pub fn main() {}\n    }\n}\n"):
            self.assertEqual(supervisor.rust_without_main(kept), kept)
        # Le `main` de premier niveau qui suit un sous-module est renommé, lui, même indenté et
        # même après une accolade en littéral ou en commentaire.
        source = ("mod outils {\n    fn main() -> i32 { 2 }\n}\n"
                  "const C: char = '{'; // {\n"
                  "  pub fn main() { }\n")
        out = supervisor.rust_without_main(source)
        self.assertIn("    fn main() -> i32 { 2 }", out)
        self.assertIn("  pub fn __moodit_student_main() { }", out)

    def test_rust_main_after_code_or_attribute_on_its_line_is_renamed(self):
        # L'ancre de début de ligne seule laissait ces `main` en place : doublon avec celui du
        # serveur (E0428), 0 sur une réponse juste.
        renamed = "fn __moodit_student_main()"
        for source in ("fn doubler(n: i32) -> i32 { n * 2 } fn main() {}\n",
                       "struct S; pub fn main() {}\n",
                       "#[allow(dead_code)] fn main() {}\n",
                       "#[allow(dead_code)]\n#[inline] pub fn main() {}\n"):
            out = supervisor.rust_without_main(source)
            self.assertIn(renamed, out, source)
            self.assertNotRegex(out, r"fn\s+main\b", source)
        # Le reste de la ligne est intact, attributs compris.
        self.assertEqual(
            supervisor.rust_without_main("fn f() -> i32 { 2 } #[inline] fn main() {}"),
            "fn f() -> i32 { 2 } #[inline] fn __moodit_student_main() {}")
        # Sur une même ligne aussi, seul le premier niveau est renommé.
        for kept in ("mod m { fn main() {} }\n", "impl A { #[inline] fn main() {} }\n"):
            self.assertEqual(supervisor.rust_without_main(kept), kept)

    def test_digit_separator_follows_the_numeric_token_only(self):
        # Le jeton est suivi pendant le balayage au lieu d'être retrouvé en remontant : mêmes
        # décisions qu'avant sur les formes réelles.
        blank = supervisor.blank_code
        for kept in ("long a = 1'000'000;", "int b = 0xFF'FF;", "int c = 0b1010'1010;"):
            self.assertEqual(blank(kept), kept)
        # Un littéral de caractère, préfixé ou non, est blanchi : aucun jeton numérique devant.
        self.assertEqual(blank("char c = 'a'; int f();"), "char c =    ; int f();")
        self.assertEqual(blank("wchar_t c = L'a'; int f();"), "wchar_t c = L   ; int f();")
        self.assertEqual(blank("x = y1'a'; int f();"), "x = y1   ; int f();")
        # Un commentaire ou une chaîne coupe le jeton : l'apostrophe qui suit ouvre un littéral.
        self.assertEqual(blank("1/**/'0'; int f();"), "1       ; int f();")

    def test_rust_impl_blocks_keep_only_their_direct_functions(self):
        # Lecture en une passe : chaque bloc garde ses fonctions directes, pas celles d'un
        # voisin, d'une fonction imbriquée ni d'un bloc qui le suit à la même profondeur.
        source = ("struct A; struct B;\n"
                  "impl A {\n    fn un(&self) -> i32 {\n        fn dedans() -> i32 { 1 }\n"
                  "        dedans()\n    }\n}\n"
                  "fn libre() -> i32 { 0 }\n"
                  "impl B { fn deux(&mut self) -> i32 { 2 } fn trois() -> B { B } }\n")
        self.assertEqual(supervisor.rust_impl_blocks(source),
                         [("A", [("un", "&self", "i32")]),
                          ("B", [("deux", "&mut self", "i32"), ("trois", "", "B")])])
        self.assertEqual(supervisor.rust_mut_receivers(source), {"B"})
        self.assertEqual(supervisor.rust_impl_blocks(None), [])


    def test_python_grader_runs_isolated_from_its_directory(self):
        # Sans -I, sys.path[0] = /box/src, inscriptible par le code soumis : un module déposé
        # là était importé PAR LE NOTEUR (via l'`import numpy` du harnais) et y lisait le nonce.
        _, run_cmd = supervisor.exec_commands("python", "grader.py")
        self.assertEqual(run_cmd, ["python3", "-I", "grader.py"])

    def test_java_instance_method_null_string_is_null(self):
        source = supervisor.java_grader_source("return true;", "N")
        body = source[source.index("static java.lang.String mstring("):]
        body = body[:body.index("static int integer(")]
        self.assertIn('if (v.equals("null")) { return null; }', body)

    def test_rust_exec_uses_the_grading_edition(self):
        # Sans --edition, rustc compile en 2015 : « Exécuter » refusait du code que la
        # notation (édition 2021) acceptait.
        build, _ = supervisor.exec_commands("rust", "main.rs")
        self.assertEqual(build[build.index("--edition") + 1], "2021")


class Review246cTest(unittest.TestCase):
    """Troisième revue de la PR #246 : réponses justes notées fausses par les générateurs."""

    NL = "\n"

    CS_SRC = NL.join([
        "class Solution { public int Somme(int a, int b) => Calcul.Somme(a, b); }",
        "static class Calcul { public static int Somme(int a, int b) => a + b; }", ""])

    def test_canary_grader_build_failure_never_accuses(self):
        cases = [{"index": 0}, {"index": 1, "canary": "pass"}, {"index": 2, "canary": "fail"}]
        broken = supervisor.CaseOutcome(False, "x", ran=False, harness_build=True)
        outcomes = {0: outcome(True), 1: broken, 2: outcome(False)}
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "indetermines")
        # Un échec de compilation du CODE SOUMIS limité aux canaris, lui, accuse toujours.
        outcomes = {0: outcome(True), 1: outcome(False, ran=False), 2: outcome(False)}
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "incoherents")

    def test_canary_reserve_returned_as_canaries_run(self):
        self.assertEqual(supervisor.pending_canary_reserve(80.0, 2, 2), 80.0)
        self.assertEqual(supervisor.pending_canary_reserve(80.0, 2, 1), 40.0)
        self.assertEqual(supervisor.pending_canary_reserve(80.0, 2, 0), 0.0)
        self.assertEqual(supervisor.pending_canary_reserve(80.0, 0, 0), 0.0)

    def test_grader_dirs_live_outside_the_student_work_dir(self):
        directory = tempfile.mkdtemp()
        try:
            with unittest.mock.patch.object(supervisor.os, "chown", create=True) as chown:
                path = supervisor.grader_dir(directory, "noteur_tmp")
            self.assertEqual(os.path.dirname(path), directory)
            self.assertNotIn("work", os.path.relpath(path, directory))
            chown.assert_called_once_with(path, supervisor.grader_uid(), supervisor.grader_uid())
        finally:
            shutil.rmtree(directory, ignore_errors=True)
        # Sites d'appel : cf. IsolationInvariantsTest.test_grader_dirs_are_never_built_in_the_student_work_dir.


    def test_rust_method_consuming_self_is_not_proxied(self):
        src = self.NL.join([
            "struct Rect { l: i64, h: i64 }",
            "impl Rect {",
            "    fn new(l: i64, h: i64) -> Rect { Rect { l, h } }",
            "    fn aire(&self) -> i64 { self.l * self.h }",
            "    fn agrandir(&mut self, k: i64) -> i64 { self.l *= k; self.l }",
            "    fn en_texte(self) -> String { format!(\"{}\", self.l) }",
            "    fn detruire(mut self) -> i64 { self.l = 0; self.l }",
            "}", ""])
        (typ, _, methods), = supervisor.rust_object_api(supervisor.blank_code(src, rust=True))
        self.assertEqual(typ, "Rect")
        self.assertEqual([m[1] for m in methods], ["aire", "agrandir"])


    def test_null_strings_travel_as_null(self):
        java_server = supervisor.java_server_source(["Solution"])
        self.assertIn('if (v.equals("null") && !type.isPrimitive()) { return null; }', java_server)
        grader = supervisor.cs_grader_source("return true;", "N")
        server = supervisor.cs_server_source()
        for source in (grader, server):
            self.assertIn('if (s == null) { return "N"; }', source)
            self.assertIn('if (v == null) { return "N"; }', source)
        self.assertIn('if (v == "N") { return null; }', grader)
        self.assertIn('if (jeton == "N") { return null; }', server)


class Review246dTest(unittest.TestCase):
    """Revue #246 (suite) : échec de compilation du noteur, protocole Rust, `in` en C#,
    dossiers Go de l'étudiant."""

    def test_aborted_harness_build_has_its_own_prefix(self):
        # Expirée ou tuée : pas de diagnostic, et JAMAIS le préfixe que
        # deploy/check-compiled-harnesses.py classe BLOQUANT.
        for expired, code in ((True, None), (True, 0), (False, -9)):
            with self.subTest(expired=expired, code=code):
                detail = supervisor.harness_build_failure(expired, code, "contre le code soumis",
                                                          "")
                self.assertTrue(detail.startswith(supervisor.HARNESS_BUILD_ABORTED))
                self.assertFalse(detail.startswith(supervisor.HARNESS_BUILD_ERROR))
                self.assertTrue(supervisor.is_harness_build_failure(detail))
        detail = supervisor.harness_build_failure(False, 1, "contre le code soumis", "CS0117")
        self.assertEqual(detail, supervisor.HARNESS_BUILD_ERROR + " contre le code soumis :\nCS0117")
        self.assertTrue(supervisor.is_harness_build_failure(detail))
        self.assertFalse(supervisor.is_harness_build_failure(
            "Échec de compilation :\n" + supervisor.HARNESS_BUILD_ABORTED))
        self.assertFalse(supervisor.is_harness_build_failure(None))

    def test_aborted_harness_build_stays_inconclusive(self):
        runners = dict(supervisor.RUNNERS)
        directory = tempfile.mkdtemp()
        box, base_env = supervisor.BOX, supervisor.base_env
        supervisor.BOX = directory
        supervisor.base_env = lambda case_dir: {"HOME": directory, "TMPDIR": directory}
        try:
            supervisor.RUNNERS["Java"] = lambda *a: (None, supervisor.harness_build_failure(
                True, None, "contre le code soumis", ""))
            issue = supervisor.execute_case("Java", {"index": 0}, 10)[0]
            self.assertTrue(issue.harness_build)
            self.assertTrue(supervisor.inconclusive(issue))
        finally:
            supervisor.BOX, supervisor.base_env = box, base_env
            supervisor.RUNNERS.clear()
            supervisor.RUNNERS.update(runners)
            shutil.rmtree(directory, ignore_errors=True)

    def test_rust_free_functions_named_like_object_ops(self):
        # Une fonction libre `method` ou `new` était prise pour une opération objet : le
        # serveur répondait « fonction inconnue » à une réponse juste.
        methods = [("i32", "method", ["i32"]), ("i32", "new", [])]
        grader = supervisor.rust_grader_source(methods, "method(3) == 6", "N")
        self.assertIn('id.clone() + "|call|method"', grader)
        self.assertIn('id.clone() + "|call|new"', grader)
        server = supervisor.rust_server_source(methods, "fn method(x: i32) -> i32 { x * 2 }")
        self.assertIn('} else if premier == "call" {', server)
        self.assertIn('        "method" => {', server)
        self.assertNotIn("premier.clone()", server)

    def test_csharp_in_parameter_converted_by_value(self):
        server = supervisor.cs_server_source()
        # Inventaire : `in` se passe comme une valeur, `ref`/`out` ne sont pas transportables.
        self.assertIn('r = pi.IsIn && !pi.IsOut ? Ref(pt.GetElementType()) : "x";', server)
        # Conversion : vers le type ÉLÉMENT d'un paramètre `in` (int& -> int).
        self.assertIn("if (cible.IsByRef) { cible = cible.GetElementType(); }", server)
        self.assertIn("return Convert.ChangeType(v, cible, INV);", server)

    @unittest.skipUnless(os.name == "posix", "liens symboliques : POSIX requis")
    def test_go_student_dirs_reset_between_cases(self):
        # chown SIMULÉ : le vrai exige root, et ce test ne tournait alors nulle part (la CI
        # lance la suite sous un compte ordinaire). Le propriétaire demandé reste vérifié.
        directory = tempfile.mkdtemp()
        box = supervisor.BOX
        supervisor.BOX = directory
        try:
            with unittest.mock.patch.object(supervisor.os, "chown", create=True) as chown:
                supervisor.reset_go_student_dirs()
                for name in supervisor.GO_STUDENT_DIRS:
                    chown.assert_any_call(os.path.join(directory, name),
                                          supervisor.STUDENT_UID, supervisor.STUDENT_GID)
                    with open(os.path.join(directory, name, "plein"), "w") as f:
                        f.write("x")
                supervisor.reset_go_student_dirs(keep_cache=True)
                self.assertEqual(os.listdir(os.path.join(directory, "gopath_etu")), [])
                self.assertEqual(os.listdir(os.path.join(directory, "gocache_etu")), ["plein"])
                # Un lien posé par l'étudiant est retiré, jamais suivi.
                shutil.rmtree(os.path.join(directory, "gopath_etu"))
                cible = tempfile.mkdtemp()
                open(os.path.join(cible, "garde"), "w").close()
                os.symlink(cible, os.path.join(directory, "gopath_etu"))
                supervisor.reset_go_student_dirs(keep_cache=True)
                self.assertFalse(os.path.islink(os.path.join(directory, "gopath_etu")))
                self.assertTrue(os.path.exists(os.path.join(cible, "garde")))
                shutil.rmtree(cible, ignore_errors=True)
        finally:
            supervisor.BOX = box
            shutil.rmtree(directory, ignore_errors=True)

    def test_go_student_dirs_only_for_go(self):
        # Les dossiers ne sont plus créés au démarrage pour tous les langages.
        with open(supervisor.__file__, encoding="utf-8") as f:
            source = f.read()
        main_body = source.split("\ndef main():", 1)[1]
        # Un seul appel, et sous la garde du langage Go.
        self.assertEqual(1, main_body.count("reset_go_student_dirs("))
        call = main_body.index("reset_go_student_dirs(")
        guard = main_body.rfind('if language == "go":', 0, call)
        self.assertGreaterEqual(guard, 0)
        self.assertEqual(0, main_body.count("\n    if ", guard + 1, call))


class Review246eTest(unittest.TestCase):
    """Revue exhaustive de la PR #246 : réponses justes notées 0 ou accusées à tort."""

    NL = "\n"

    def setUp(self):
        supervisor.EVENTS.clear()

    # ── Canaris ──────────────────────────────────────────────────────────────────────────
    def test_frozen_pass_canary_does_not_accuse_when_the_other_is_confirmed(self):
        # Hôte chargé : le canari « pass » expire ou son noteur est tué, le canari « fail »
        # échoue normalement, un cas réel passe. Aucune falsification possible ici.
        cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"}, {"index": 2}]
        for frozen in (supervisor.CaseOutcome(False, "expire", ran=True, timed_out=True),
                       supervisor.CaseOutcome(False, "tue", ran=True, killed=True)):
            outcomes = {0: frozen,
                        1: supervisor.CaseOutcome(False, "echoue comme prevu", ran=True),
                        2: supervisor.CaseOutcome(True, None, ran=True)}
            self.assertEqual(supervisor.canary_verdict(cases, outcomes), "indetermines")
            self.assertEqual(supervisor.EVENTS, [])

    def test_frozen_fail_canary_confirms_nothing(self):
        # Les DEUX canaris gelés, un cas réel vert : le canari « fail » gelé a « échoué », mais
        # ce n'est pas une confirmation — le gel sélectif reste accusé, tué comme expiré.
        cases = [{"index": 0, "canary": "pass"}, {"index": 1, "canary": "fail"}, {"index": 2}]
        outcomes = {0: supervisor.CaseOutcome(False, "tue", ran=True, killed=True),
                    1: supervisor.CaseOutcome(False, "expire", ran=True, timed_out=True),
                    2: supervisor.CaseOutcome(True, None, ran=True)}
        self.assertEqual(supervisor.canary_verdict(cases, outcomes), "incoherents")

    # ── Go ───────────────────────────────────────────────────────────────────────────────
    GO_POINTER = ("package main\n\n"
                  "type Rectangle struct {\n\tlargeur int\n\thauteur int\n}\n\n"
                  "func (r *Rectangle) aire() int { return r.largeur * r.hauteur }\n"
                  "func (r *Rectangle) agrandir(k int) int { r.largeur *= k; return r.largeur }\n"
                  "func (r Rectangle) perimetre() int { return 2 * (r.largeur + r.hauteur) }\n")


    def test_harness_mentions_whole_words_only(self):
        self.assertTrue(supervisor.harness_mentions("return max(1, 2) == 2", "max"))
        self.assertFalse(supervisor.harness_mentions("return maximum(1, 2) == 2", "max"))
        self.assertFalse(supervisor.harness_mentions("return le_max(1, 2) == 2", "max"))
        self.assertFalse(supervisor.harness_mentions(None, "max"))
        # Une chaîne ou un commentaire n'appelle rien (revue #246 : un `max` cité en commentaire
        # faisait refuser la fonction d'aide d'une réponse juste).
        self.assertFalse(supervisor.harness_mentions('return f() == "max"', "max"))

    # ── C / C++ ──────────────────────────────────────────────────────────────────────────
    def test_c_probe_plan_is_bounded(self):
        names = ["f%d" % i for i in range(5000)]
        plan = supervisor.c_probe_plan(names)
        self.assertEqual(len(plan), supervisor.C_PROBE_MAX + 1)
        self.assertEqual([n for group in plan for n in group], names)
        self.assertEqual(supervisor.c_probe_plan(["a", "b"]), [["a"], ["b"]])

    def test_c_reserved_probes_do_not_grow_with_the_names(self):
        calls = []

        def fake_run_proc(cmd, *args):
            calls.append(cmd)
            return 1, False                    # toute sonde échoue : pire cas

        directory = tempfile.mkdtemp()
        try:
            with unittest.mock.patch.object(supervisor, "run_proc", fake_run_proc), \
                    unittest.mock.patch.object(supervisor, "write_private"):
                found = supervisor.c_reserved_names(["f%d" % i for i in range(3000)],
                                                    "g++", "-std=c++17", directory, {})
        finally:
            shutil.rmtree(directory, ignore_errors=True)
        self.assertEqual(len(found), 3000)
        self.assertEqual(len(calls), supervisor.C_PROBE_MAX + 2)


    # ── Rust ─────────────────────────────────────────────────────────────────────────────
    def test_rust_unit_struct_is_proxied(self):
        for declaration in ("struct Calculatrice;", "struct Calculatrice {}"):
            src = self.NL.join([
                declaration,
                "impl Calculatrice {",
                "    fn additionner(&self, a: i32, b: i32) -> i32 { a + b }",
                "}", ""])
            extraction = supervisor.blank_code(src, rust=True)
            fields = supervisor.rust_capture_fields(extraction)
            self.assertEqual(fields, {"Calculatrice": []}, declaration)
            obj_list = supervisor.rust_object_api(extraction)
            self.assertEqual([t for t, _, _ in obj_list], ["Calculatrice"], declaration)
            # Structure unité côté noteur : le harnais écrit `Calculatrice` ou `Calculatrice {}`.
            self.assertIn("struct Calculatrice;", supervisor.rust_object_stub(obj_list, fields))
            self.assertIn("moodit_pile_0.push(crate::Calculatrice {  });",
                          supervisor.rust_object_dispatch(obj_list, fields)[1])
        self.assertEqual(supervisor.rust_struct_fields("struct P(i32);\n"), {})


    def test_java_moodit_classes_are_left_out_at_every_level(self):
        # Revue #246 : seule la classe de premier niveau `Moodit*` était écartée ; une imbriquée
        # `Solution.MooditRpc` masquait le runtime du noteur dans le bouchon.
        for name in ("MooditServer", "Solution$MooditRpc", "A$B$MooditX", "Solution$1"):
            self.assertFalse(supervisor.java_listed_class(name), name)
        for name in ("Solution", "Solution$Node", "Tree$Node", "Moo"):
            self.assertTrue(supervisor.java_listed_class(name), name)

    def test_rust_struct_in_a_module_is_not_relayed(self):
        # Revue #246 : une structure de `mod geo` était relayée comme `crate::Point`, absent de
        # la racine du crate : rustc refusait le serveur sur une réponse juste.
        source = self.NL.join([
            "mod geo {",
            "    pub struct Point { pub x: i32 }",
            "    impl Point {",
            "        pub fn new(x: i32) -> Self { Point { x } }",
            "        pub fn get(&self) -> i32 { self.x }",
            "    }",
            "}",
            "struct Carre { c: i32 }",
            "impl Carre {",
            "    fn new(c: i32) -> Self { Carre { c } }",
            "    fn aire(&self) -> i32 { self.c * self.c }",
            "}",
            "pub fn double(n: i32) -> i32 { n * 2 }", ""])
        self.assertEqual([t for t, _, _ in supervisor.rust_object_api(source)], ["Carre"])
        self.assertEqual(list(supervisor.rust_struct_fields(source)), ["Carre"])
        self.assertEqual([t for t, _ in supervisor.rust_impl_blocks(source)], ["Carre"])
        # Réexportée à la racine (`pub use geo::Point;`), elle est joignable par `crate::Point` :
        # l'écarter notait 0 une réponse juste qui passait avant ce filtre.
        for use in ("pub use geo::Point;", "use geo::Point;", "use geo::{Point, Autre};"):
            rooted = source + use + self.NL
            self.assertEqual(sorted(t for t, _, _ in supervisor.rust_object_api(rooted)),
                             ["Carre", "Point"], use)
            self.assertEqual(sorted(supervisor.rust_struct_fields(rooted)), ["Carre", "Point"])
        # Deux `Point` dans deux modules, un seul remonté : ambigu, non relayé (la fusion de
        # leurs champs et méthodes faisait refuser le serveur par rustc).
        twice = ("mod a {\n    pub struct Point { pub x: i32 }\n    impl Point {\n"
                 "        pub fn new(x: i32) -> Self { Point { x } }\n"
                 "        pub fn gx(&self) -> i32 { self.x }\n    }\n}\n"
                 "mod b {\n    pub struct Point { pub y: f64 }\n    impl Point {\n"
                 "        pub fn hy(&self) -> f64 { self.y }\n    }\n}\npub use a::Point;\n")
        self.assertEqual([], [t for t, _, _ in supervisor.rust_object_api(twice)])
        self.assertEqual(supervisor.rust_root_names("use std::io::Write;\nmod m { use a::B; }\n"
                                                    "use x::{Y, Z as W};\n"), {"Write", "Y"})

    def test_java_private_members_are_read_from_javap(self):
        self.assertEqual({"private", "static"},
                         supervisor.java_member("  private static int calc(int);")["mods"])
        member = supervisor.java_member("  int g(int, java.util.Map<java.lang.String, java.lang.Integer>);")
        self.assertEqual(["int", "java.util.Map<java.lang.String, java.lang.Integer>"], member["params"])
        self.assertIsNone(supervisor.java_member("  int largeur;"))
        self.assertIsNone(supervisor.java_member("  static {};"))

    def test_java_nearest_declaration_decides_private_inheritance(self):
        # Base : f privée ; D, sa fille, déclare une STATIQUE f() : le bouchon de Base ne la porte
        # plus (le bouchon public serait hérité, « static method cannot hide »). Mid redéclare
        # u en public : c'est son bouchon qui la porte, D l'hérite de lui.
        javap = self.NL.join([
            'Compiled from "S.java"', "class Base {", "  Base();", "  private int f();",
            "  private int u(int);", "  private int g();", "}",
            'Compiled from "S.java"', "class Mid extends Base {", "  Mid();", "  public int u(int);", "}",
            'Compiled from "S.java"', "class D extends Mid {", "  D();", "  static int f();", "}", ""])
        _, shapes, _, _ = supervisor.java_api_model(javap, "D", "")
        by = {s["name"]: s for s in shapes}
        self.assertEqual(["g"], sorted(m[1] for m in by["Base"]["methods"]))
        self.assertEqual([("int", "u", ["int"])], by["Mid"]["methods"])
        self.assertEqual("Base", by["Mid"]["extends"])
        self.assertEqual([("int", "f", [])], by["D"]["statics"])

    def test_java_hidden_inherited_member_of_the_other_form_is_dropped(self):
        # Inverse : Base a une STATIQUE privée f(int), D une méthode d'instance f(int).
        javap = self.NL.join([
            'Compiled from "S.java"', "class Base {", "  Base();", "  private static int f(int);", "}",
            'Compiled from "S.java"', "class D extends Base {", "  D();", "  int f(int);", "}", ""])
        _, shapes, _, _ = supervisor.java_api_model(javap, "D", "")
        by = {s["name"]: s for s in shapes}
        self.assertEqual([], by["Base"]["statics"])
        self.assertEqual([("int", "f", ["int"])], by["D"]["methods"])

    def test_java_equality_is_relayed_to_the_submitted_object(self):
        # L'égalité, le hachage et le texte des bouchons sont RELAYÉS (MooditObjet) : equals
        # redéfini, record ou mère du JDK décident côté code soumis, comme en direct. Le bouchon
        # héritait de l'égalité d'identité, et `!a.equals(b)` réussissait pour toute soumission.
        grader = supervisor.java_grader_source("return true;", "N")
        self.assertIn('MooditRpc.mboolean(__h, "equals(java.lang.Object)"', grader)
        self.assertIn('MooditRpc.minteger(__h, "hashCode()"', grader)
        self.assertIn('MooditRpc.mstring(__h, "toString()"', grader)
        # Une surcharge `equals(Point)` est relayée telle quelle : Java la choisit entre deux Point.
        javap = ('Compiled from "S.java"\nclass Point {\n  Point(int);\n'
                 '  public boolean equals(Point);\n}\n')
        _, shapes, _, _ = supervisor.java_api_model(javap, "Point", "")
        self.assertEqual([("boolean", "equals", ["Point"])], shapes[0]["methods"])

    def test_harness_that_catches_flags_cross_checking(self):
        java = "try { Solution.fact(-1); return false; } catch (RuntimeException e) { return true; }"
        self.assertTrue(supervisor.harness_catches(java, "java"))
        self.assertFalse(supervisor.harness_catches("return Solution.fact(5) == 120;", "java"))
        # Texte brut : un text block à guillemets impairs ne cache plus le `catch` qui suit (le
        # blanchiment l'avalait), et un mot dans une chaîne ne coûte qu'une contre-vérification.
        block = ('String t = """\n  il a dit "bonjour\n  """;\n'
                 "try { return Solution.fact(-1) == 0; } catch (Throwable e) { return true; }")
        self.assertTrue(supervisor.harness_catches(block, "java"))
        self.assertTrue(supervisor.harness_catches('return Solution.f("catch") == 1;', "java"))
        go = "defer func() { recover() }()\nreturn Fact(5) == 120"
        self.assertTrue(supervisor.harness_catches(go, "go"))
        self.assertFalse(supervisor.harness_catches("return Fact(5) == 120", "go"))
        # Branchés dans les runners (le drapeau n'a d'effet que posé là).
        go_src = runner_source(supervisor.run_go_rpc)
        self.assertIn("    EXIT_STATE.verify_pass = True\n", go_src)
        java_src = inspect.getsource(supervisor.run_java_rpc)
        self.assertIn('harness_catches(harness, "java")', java_src)
        # L'égalité Java n'en a plus besoin : equals est relayé au code soumis (MooditObjet).
        self.assertNotIn("java_equality_classes", java_src)


    def test_harness_is_inserted_verbatim_in_every_compiled_program(self):
        # Une chaîne sur PLUSIEURS lignes garde sa valeur (indentée, `a<saut>b` devenait
        # `a<saut>    b` : 0 sans relecture sur une réponse juste) ; U+2028 et \x0c restent dans
        # leur chaîne (splitlines() y coupait).
        go = 'attendu := `a\nb`\nreturn Joindre("a", "b") == attendu + "\u2028\x0c"'
        self.assertIn(go, supervisor.go_grader_text(supervisor.GoModel(GO_INV), go, "N"))
        self.assertIn(go, supervisor.direct_go_source(go))
        rust = 'let attendu = "a\nb";\nf() == attendu'
        self.assertIn(rust, supervisor.direct_rust_source("fn f() -> String { String::new() }", rust))
        cpp = 'const char *a = R"(x\ny)";\nreturn f() == 1;'
        self.assertIn(cpp, supervisor.direct_c_source("int f(){return 1;}", cpp, cpp=True))
        cs = 'string a = @"x\ny";\nreturn a.Length == 3;'
        self.assertIn(cs, supervisor.cs_grader_source(cs, "N"))
        java = 'String a = "x\u2028y";\nreturn a.length() == 3;'
        self.assertIn(java, supervisor.java_grader_source(java, "N"))
        self.assertIn(java, supervisor.direct_java_source(java))
        self.assertIn(cpp, supervisor.cpp_grader_source(cpp_model(), cpp, "N"))
        self.assertIn(rust, supervisor.rust_grader_source([("String", "f", [])], rust, "N"))
        self.assertIn(cs, supervisor.direct_cs_source("class S {}", cs))

    def test_strings_travel_without_utf8_normalisation(self):
        # Java et C# : unités UTF-16 (une demi-paire isolée survit) ; Go : octets en hexadécimal
        # dans le JSON (un octet UTF-8 invalide survit), dans les deux sens.
        java = supervisor.java_grader_source("return true;", "N") + supervisor.java_server_source(["Solution"])
        self.assertEqual(2, java.count('String.format("%04x", (int) s.charAt(i))'))
        self.assertNotIn("getBytes(java.nio.charset.StandardCharsets.UTF_8)", java)
        cs = supervisor.cs_grader_source("return true;", "N") + supervisor.cs_server_source()
        # Hexe du noteur, Hexe et EnHex (état d'une structure) du serveur.
        self.assertEqual(3, cs.count('((int) c).ToString("x4")'))
        self.assertNotIn("Encoding.UTF8.GetBytes(s)", cs)
        with open(supervisor.GO_RT, encoding="utf-8") as f:
            runtime = f.read()
        self.assertIn('e.ecris("s" + hex.EncodeToString([]byte(v.String())) + ";")', runtime)
        self.assertIn("b, err := hex.DecodeString(corps)\n\t\tif err != nil {\n\t\t\td.echec(\"chaîne\")",
                      runtime)


    def test_java_server_calls_statics_only_and_relays_the_cause(self):
        server = supervisor.java_server_source(["Solution"])
        self.assertIn("java.lang.reflect.Modifier.isStatic(m.getModifiers())", server)
        self.assertIn("t instanceof java.lang.reflect.InvocationTargetException", server)
        self.assertIn("String.valueOf(cause)", server)
        self.assertNotIn("String.valueOf(t)", server)

class ServerLocalsDoNotShadowSubmittedFunctionsTest(unittest.TestCase):
    """Le serveur généré partage la portée du code soumis : aucune de ses locales ne doit porter
    un nom qu'une fonction soumise peut porter (réponse juste notée 0, faute de compiler)."""

    def test_rust_calls_submitted_functions_by_absolute_path(self):
        server = supervisor.rust_server_source(
            [("bool", "premier", ["i32"]), ("i32", "id", ["i32"]), ("String", "cle", ["String"])],
            "")
        self.assertIn("crate::premier(a0)", server)
        self.assertIn("crate::id(a0)", server)
        self.assertIn("moodit_hexe(&crate::cle(a0))", server)
        # Aucun appel par nom nu : il viserait la locale du serveur.
        self.assertIsNone(re.search(r"(?<![:\w])(premier|id|cle)\(a0\)", server))

    def test_rust_field_locals_are_prefixed(self):
        obj_list = [("Point", [], [("i32", "somme", [])])]
        _, branches = supervisor.rust_object_dispatch(obj_list, {"Point": [("id", "i32"),
                                                                            ("args", "i32")]})
        self.assertIn("let moodit_c_id = ", branches)
        self.assertIn("Point { id: moodit_c_id, args: moodit_c_args }", branches)
        self.assertNotIn("let id = ", branches)
        self.assertNotIn("let args = ", branches)


    def test_c_server_locals_and_parameters_are_prefixed(self):
        server = supervisor.c_server_source([("int", "id", ["int"]), ("int", "nom", ["int"])], "")
        self.assertIn("moodit_traite(const char *moodit_id, const char *moodit_op,", server)
        self.assertIn("int moodit_a0 = moodit_lit_int(moodit_jeton());", server)
        self.assertIn('moodit_id, (int) id(moodit_a0));', server)
        self.assertIn('moodit_id, (int) nom(moodit_a0));', server)
        traite = server.split("static void moodit_traite(", 1)[1].split("\nint main(void)")[0]
        self.assertIsNone(re.search(r"(?<![\w\"|])(id|op|nom|a0)(?![\w(\"])", traite))
        # C++ : l'appel est QUALIFIÉ (`using namespace std;` rendait ambiguë une fonction soumise
        # au nom d'un type de la bibliothèque : `divides`, `plus`…), locales préfixées aussi.
        inv = {"functions": [{"name": n, "ret": "int", "params": [["int", False]], "tparams": [],
                              "variadic": False, "ns": [], "defined": True} for n in ("id", "nom", "K", "Z")],
               "types": [], "usings": [], "std_exceptions": []}
        cpp = supervisor.cpp_server_source(cpp_model(inv), "")
        for name in ("id", "nom", "K", "Z"):
            self.assertIn("::%s(" % name, cpp)
        code = re.sub(r'"(?:[^"\\]|\\.)*"|//[^\n]*', " ", cpp.split("#undef main", 1)[1])
        self.assertIsNone(re.search(r"(?<![\w:])(id|op|nom|a0|K|Z|T|t|p)(?![\w])", code))


    def test_rust_functions_are_read_wherever_they_start_on_the_line(self):
        # `impl R { fn get(&self) -> i32 { self.v } }` sur une ligne : la méthode n'était pas
        # vue (ancre de début de ligne), et une réponse juste rendait « aucune fonction
        # exploitable ». Même chose pour une seconde fonction sur la même ligne.
        one_line = "struct R { v: i32 }\nimpl R { fn get(&self) -> i32 { self.v } }\n"
        self.assertEqual(supervisor.rust_object_api(one_line), [("R", [], [("i32", "get", [])])])
        two = "struct R { v: i32 }\nimpl R {\n    fn new(a: i32) -> R { R { v: a } } pub fn get(&self) -> i32 { self.v }\n}\n"
        self.assertEqual(supervisor.rust_object_api(two),
                         [("R", [("new", ["i32"])], [("i32", "get", [])])])
        self.assertEqual(
            supervisor.rust_signatures("fn a(x: i32) -> i32 { x } fn b(x: i32) -> i32 { x }\n"),
            [("i32", "a", ["i32"]), ("i32", "b", ["i32"])])
        # Une fonction IMBRIQUÉE n'est ni une méthode du type ni une fonction libre.
        nested = ("struct R { v: i32 }\nimpl R {\n    fn get(&self) -> i32 {\n"
                  "        fn aide(x: i32) -> i32 { x }\n        aide(self.v)\n    }\n}\n")
        self.assertEqual(supervisor.rust_object_api(nested), [("R", [], [("i32", "get", [])])])
        self.assertEqual(supervisor.rust_signatures(
            "fn a(x: i32) -> i32 {\n    fn dedans(y: i32) -> i32 { y }\n    dedans(x)\n}\n"),
            [("i32", "a", ["i32"])])
        self.assertEqual(supervisor.rust_mut_receivers(
            "struct R { v: i32 }\nimpl R { fn inc(&mut self) -> i32 { self.v += 1; self.v } }\n"),
            {"R"})

    def test_rust_server_lives_in_its_own_module(self):
        # Un module enfant ne voit aucun nom du parent sans le nommer : une `const id`, un
        # `static args`, un `type Result<T>` ou une `struct Vec` soumis ne peuvent plus prendre
        # la place d'un nom du serveur.
        obj_list = [("Rect", [("new", ["i32"])], [("i32", "aire", [])])]
        server = supervisor.rust_server_source([("i32", "f", ["i32"])], "const id: i32 = 1;\n",
                                               obj_list)
        head, module = server.split("\nmod moodit_srv {\n", 1)
        self.assertIn("const id: i32 = 1;", head)
        self.assertNotIn("fn moodit_", head)
        body, tail = module.rsplit("\n}\n\nfn main() {\n", 1)
        self.assertEqual(tail, "    moodit_srv::moodit_serve();\n}\n")
        self.assertIn("pub fn moodit_serve() {", body)
        # Tout ce qui vient du code soumis est atteint par un chemin absolu.
        self.assertIn("crate::f(a0)", body)
        self.assertIn("Vec<crate::Rect>", body)
        self.assertIn("crate::Rect::new(a0)", body)
        self.assertIsNone(re.search(r"(?<!crate::)\bRect\b(?!\")", body.replace("|Rect", "")))


    def test_c_server_includes_no_header_and_names_only_its_own_identifiers(self):
        # Compilé APRÈS le code soumis, dans la même unité : tout en-tête y déclarait des
        # centaines de noms que l'étudiant a le droit de porter (une fonction d'aide `index`,
        # `remove`, `div`, `rand`, `exit`…, une macro `abs(x)`), et sa réponse ne compilait plus.
        keywords = set("""static extern const char int long double void if else return while for
            sizeof new ifdef endif __asm__ __SIZE_TYPE__ __cplusplus define undef main C
            template class constexpr __is_constructible
            __moodit_student_main""".split())
        # C++ : seulement des mots #undef après le code soumis (CPP_SERVER_KEYWORDS), les
        # exceptions de la bibliothèque qu'il déclare et ses propres noms.
        cpp_words = set(supervisor.CPP_SERVER_KEYWORDS) | set(CPP_INV["std_exceptions"])
        cases = ((supervisor.c_server_source([("int", "f", ["int", "long", "double"])], ""), set()),
                 (supervisor.cpp_server_source(cpp_model(), ""), cpp_words | {"Carre", "what", "l"}))
        for server, extra in cases:
            self.assertNotIn("#include", server)
            # Hors chaînes, littéraux de caractère et commentaires.
            code = re.sub(r'"(?:[^"\\]|\\.)*"' + r"|'(?:[^'\\]|\\.)*'" + r"|/\*.*?\*/|//[^\n]*", " ",
                          server, flags=re.S)
            foreign = {w for w in re.findall(r"(?<!\w)[A-Za-z_]\w*", code)
                       if not w.startswith("moodit_") and w not in keywords | extra
                       and w not in ("f", "Rect", "aire")}
            self.assertEqual(foreign, set(), "noms hors du serveur : %s" % sorted(foreign))

    def test_c_symbols_defined_in_binary_keeps_only_bare_names(self):
        # Sortie réelle de `nm --defined-only` dans l'image : la copie de relocalisation d'un
        # symbole de la libc porte sa version, une surcharge C++ est décorée.
        clean = ("0000000000404050 B stdin@GLIBC_2.2.5\n0000000000404040 B stdout@GLIBC_2.2.5\n"
                 "00000000004011d6 T _Z4freeP1N\n0000000000401136 T doubler\n"
                 "0000000000401196 t moodit_jeton\n")
        self.assertEqual(supervisor.c_symbols_defined_in_binary(clean), [])
        self.assertEqual(supervisor.c_symbols_defined_in_binary(
            clean + "00000000004011b6 T printf\n0000000000404060 B stdout\n"
                    "00000000004011c6 t malloc\n00000000004011d6 T free\n"),
            ["printf", "malloc", "free", "stdout"])
        self.assertEqual(supervisor.c_symbols_defined_in_binary(""), [])
        self.assertEqual(supervisor.c_symbols_defined_in_binary(None), [])

    def test_c_versioned_function_is_a_submitted_definition_versioned_data_is_not(self):
        # Une DONNÉE versionnée est la copie de relocalisation d'un symbole de la libc ; une
        # FONCTION versionnée ne peut venir que du code soumis (`.symver mon_free,free@@GLIBC…`).
        self.assertEqual(supervisor.c_symbols_defined_in_binary(
            "0000000000404050 B stdin@GLIBC_2.2.5\n0000000000404040 B stdout@GLIBC_2.2.5\n"), [])
        self.assertEqual(supervisor.c_symbols_defined_in_binary(
            "0000000000401126 T free@@GLIBC_2.2.5\n0000000000401136 t printf@GLIBC_2.2.5\n"
            "0000000000404040 B stdout@GLIBC_2.2.5\n"), ["printf", "free"])
        # Texte ou lignes, avec ou sans fin de ligne.
        self.assertEqual(supervisor.c_symbols_defined_in_binary(
            ["0000000000401126 T malloc\n", "\n", "U\n"]), ["malloc"])

    def test_c_nm_output_is_read_whole_not_head_and_tail(self):
        # Au-delà du plafond, read_capped ne rend que la tête et la queue : une coupure au milieu
        # de `liste_free` fabriquait le nom `free` (réponse honnête refusée), et une vraie
        # redéfinition placée au milieu n'était plus vue.
        cap = supervisor.OUTPUT_CAP
        line = "0000000000401126 T %s\n"
        padding = "".join(line % ("a_%06d" % i) for i in range(cap // 20))
        filler = "".join(line % ("z_%06d" % i) for i in range(cap // 20))
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "nm.out")
            # 1. Coupure fabriquée : la tête de read_capped (cap // 2 octets) s'arrête sur `free`,
            #    au milieu de `free_liste`.
            cut = "0000000000401126 T free"
            room = cap // 2 - len(cut)
            whole = room // len(line % "a_000000") - 1
            head = padding[:whole * len(line % "a_000000")]
            head += line % ("p" * (room - len(head) - len(line % "")))
            self.assertEqual(len(head + cut), cap // 2)
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(head + cut + "_liste\n" + filler + filler)
            self.assertGreater(os.path.getsize(path), cap)
            self.assertEqual(supervisor.c_symbols_defined_in_binary(
                supervisor.read_capped(path)), ["free"])          # le défaut d'origine
            self.assertEqual(supervisor.c_binary_linked_symbols(0, False, path), [])
            # 2. Redéfinition au milieu : invisible par tête + queue, vue en entier.
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(padding + line % "free" + filler)
            self.assertEqual(supervisor.c_symbols_defined_in_binary(
                supervisor.read_capped(path)), [])                # le défaut d'origine
            self.assertEqual(supervisor.c_binary_linked_symbols(0, False, path), ["free"])

    def test_c_failed_nm_refuses_nothing(self):
        # nm en échec, expiré ou sans sortie lisible : pas de refus. Ce n'est qu'un diagnostic.
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "nm.out")
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write("0000000000401126 T free\n")
            self.assertEqual(supervisor.c_binary_linked_symbols(0, False, path), ["free"])
            self.assertEqual(supervisor.c_binary_linked_symbols(1, False, path), [])
            self.assertEqual(supervisor.c_binary_linked_symbols(-9, False, path), [])
            self.assertEqual(supervisor.c_binary_linked_symbols(0, True, path), [])
            self.assertEqual(supervisor.c_binary_linked_symbols(
                0, False, os.path.join(d, "absent")), [])
            self.assertEqual(supervisor.c_binary_linked_symbols(0, False, d), [])


class SqliteExecTest(unittest.TestCase):
    """Revue #246 : le programme SQL porte les sentinelles au nonce, et le code soumis tourne
    dans le meme processus sqlite3. Mode -safe, et programme livre par stdin (root l'ouvre)."""

    def test_sqlite_runs_in_safe_mode_and_reads_its_program_from_stdin(self):
        compile_cmd, run_cmd = supervisor.exec_commands("sqlite3", "main.sql")
        self.assertIsNone(compile_cmd)
        self.assertEqual(run_cmd, ["sqlite3", "-safe", "-bail", "-batch", ":memory:"])
        # Le fichier n'est plus ouvert par le processus lui-meme (redirection d'un sh).
        self.assertNotIn("main.sql", " ".join(run_cmd))


class Review246ExtractionTest(unittest.TestCase):
    """Revue #246 : extraction bornee en temps (C++, Go, C#), espace de noms C++ nomme, et
    processus soumis designe a l'OOM avant le superviseur."""

    NL = chr(10)


    @unittest.skipUnless(os.path.exists("/proc/self/oom_score_adj"), "Linux ; couvert en CI")
    def test_student_process_is_the_oom_victim(self):
        r = subprocess.run(["cat", "/proc/self/oom_score_adj"], capture_output=True, text=True,
                           preexec_fn=supervisor.mark_oom_victim)
        self.assertEqual(r.stdout.strip(), "1000")


def run_bpf(program, arch, nr, arg1):
    """Interprète le sous-ensemble BPF du filtre étudiant (ld abs, jeq k, ret k)."""
    data = {0: nr & 0xFFFFFFFF, 4: arch, 24: arg1 & 0xFFFFFFFF}
    acc, pc = 0, 0
    while True:
        code, jt, jf, k = program[pc]
        if code == 0x20:
            acc = data[k]
            pc += 1
        elif code == 0x15:
            pc += 1 + (jt if acc == k else jf)
        elif code == 0x06:
            return k
        else:
            raise AssertionError("instruction inattendue %r" % (program[pc],))


class OomAndLockIsolationTest(unittest.TestCase):
    """Le superviseur (PID 1) est à -1000 : CHAQUE processus qu'il lance doit remonter son
    oom_score_adj, sans quoi il hériterait d'un -1000 intuable ; et les processus de l'UID
    étudiant ne posent aucun verrou d'enregistrement (mémoire noyau que le cgroup ne compte pas)."""

    def launch_calls(self, preexec):
        """Appels de mark_oom_victim / install_student_filter faits par un preexec_fn, sans rien
        changer au processus de test (setuid, setsid… et rlimits remplacés)."""
        marks, locks = [], []
        # create=True : setsid, setuid… n'existent pas sous Windows, où ces tests tournent aussi.
        with unittest.mock.patch.multiple(
                supervisor.os, create=True, setsid=unittest.mock.DEFAULT,
                setgroups=unittest.mock.DEFAULT,
                setgid=unittest.mock.DEFAULT, setuid=unittest.mock.DEFAULT,
                umask=unittest.mock.DEFAULT), \
                unittest.mock.patch.object(supervisor, "resource", unittest.mock.Mock()), \
                unittest.mock.patch.object(supervisor, "mark_oom_victim",
                                           lambda *a: marks.append(a)), \
                unittest.mock.patch.object(supervisor, "install_student_filter",
                                           lambda: locks.append(True)):
            preexec()
        return marks, locks

    def test_every_launch_raises_its_oom_score(self):
        # Le code soumis (exécution, compilation) est la PREMIÈRE victime ; le noteur et les
        # compilations root passent après lui. Aucun ne garde le -1000 du superviseur.
        self.assertEqual(self.launch_calls(supervisor.demote_student)[0], [()])
        self.assertEqual(self.launch_calls(supervisor.preexec_student_compile)[0], [()])
        self.assertEqual(self.launch_calls(supervisor.demote_grader)[0],
                         [(supervisor.OOM_ADJ_TRUSTED,)])
        self.assertEqual(self.launch_calls(supervisor.preexec_compile)[0],
                         [(supervisor.OOM_ADJ_TRUSTED,)])
        self.assertEqual(supervisor.OOM_ADJ_SUBMITTED, 1000)
        self.assertGreater(supervisor.OOM_ADJ_SUBMITTED, supervisor.OOM_ADJ_TRUSTED)
        self.assertGreater(supervisor.OOM_ADJ_TRUSTED, 0)

    def test_launch_wrapper_raises_first_then_lets_the_preexec_choose(self):
        # forbid_core_dumps est FAUX ici : le vrai poserait RLIMIT_CORE (1, 1) sur le processus
        # de TEST lui-même (échec si sa limite dure vaut 0, et effet de bord sur les suivants).
        calls = []
        with unittest.mock.patch.object(supervisor, "mark_oom_victim",
                                        lambda *a: calls.append(("mark",) + a)), \
                 unittest.mock.patch.object(supervisor, "forbid_core_dumps",
                                           lambda: calls.append(("core",))):
            supervisor.oom_victim_first(None)()
            supervisor.oom_victim_first(lambda: calls.append(("preexec",)))()
        self.assertEqual(calls, [("mark",), ("core",), ("mark",), ("core",), ("preexec",)])

    @unittest.skipUnless(os.name == "posix", "O_NOFOLLOW : POSIX ; couvert en CI")
    def test_run_proc_and_run_pair_always_wrap_their_preexec(self):
        # Garde contre un lancement FUTUR : même sans preexec, le processus quitte le -1000.
        captured = []

        def fake_popen(*args, **kwargs):
            captured.append(kwargs["preexec_fn"])
            raise OSError("lancement simulé")

        marks = []
        with tempfile.TemporaryDirectory() as d, \
                unittest.mock.patch.object(supervisor.subprocess, "Popen", fake_popen), \
                unittest.mock.patch.object(supervisor, "event", lambda *a, **k: None), \
                unittest.mock.patch.object(supervisor, "EXIT_STATE", supervisor.ExitState()), \
                unittest.mock.patch.object(supervisor, "demote_grader", lambda: None), \
                unittest.mock.patch.object(supervisor, "demote_student", lambda: None):
            supervisor.run_proc(["true"], d, {}, 1, os.path.join(d, "o"), os.path.join(d, "e"),
                                None)
            supervisor.run_pair(["g"], ["s"], d, {}, {}, 1, os.path.join(d, "ge"),
                                os.path.join(d, "se"))
        self.assertEqual(len(captured), 2)
        with unittest.mock.patch.object(supervisor, "mark_oom_victim",
                                        lambda *a: marks.append(a)), \
                 unittest.mock.patch.object(supervisor, "forbid_core_dumps",
                                           lambda: marks.append("core")):
            for preexec in captured:
                preexec()
        self.assertEqual(marks, [(), "core", (), "core"])

    def test_only_student_uid_processes_get_the_lock_filter(self):
        self.assertEqual(self.launch_calls(supervisor.demote_student)[1], [True])
        self.assertEqual(self.launch_calls(supervisor.preexec_student_compile)[1], [True])
        self.assertEqual(self.launch_calls(supervisor.demote_grader)[1], [])
        self.assertEqual(self.launch_calls(supervisor.preexec_compile)[1], [])

    @unittest.skipUnless(os.path.exists("/proc/self/oom_score_adj"), "Linux ; couvert en CI")
    def test_trusted_processes_are_second_victims(self):
        r = subprocess.run(["cat", "/proc/self/oom_score_adj"], capture_output=True, text=True,
                           preexec_fn=lambda: supervisor.mark_oom_victim(
                               supervisor.OOM_ADJ_TRUSTED))
        self.assertEqual(r.stdout.strip(), "500")

    def test_student_filter_denies_record_locks_and_aio_on_every_abi(self):
        program = supervisor.student_filter_program()
        deny = supervisor.SECCOMP_RET_ERRNO | 37
        nosys = supervisor.SECCOMP_RET_ERRNO | 38
        allow = supervisor.SECCOMP_RET_ALLOW
        for at, (code, jt, jf, k) in enumerate(program):
            # BPF n'accepte que des sauts EN AVANT et dans le programme.
            self.assertLess(at + 1 + max(jt, jf), len(program) + (1 if code == 0x06 else 0))
        x86_64, aarch64, i386, arm = 0xC000003E, 0xC00000B7, 0x40000003, 0x40000028
        cases = [
            (x86_64, 72, 6, deny), (x86_64, 72, 7, deny), (x86_64, 72, 37, deny),
            (x86_64, 72, 38, deny),
            (x86_64, 72, 6 + (1 << 32), deny),        # le noyau lit le mot de poids faible
            (x86_64, 0x40000000 | 72, 6, deny),       # x32
            (x86_64, 72, 5, allow), (x86_64, 72, 36, allow), (x86_64, 72, 3, allow),
            (x86_64, 73, 6, allow),                   # flock : permis
            (x86_64, 0, 6, allow),                    # autre appel, même argument
            (x86_64, 72, 13, allow),                  # F_SETLK64 n'existe pas en 64 bits
            (aarch64, 25, 6, deny), (aarch64, 25, 38, deny), (aarch64, 72, 6, allow),
            (i386, 221, 13, deny), (i386, 221, 14, deny), (i386, 55, 6, deny),
            (i386, 221, 37, deny), (i386, 221, 3, allow),
            (arm, 221, 13, deny), (arm, 55, 7, deny), (arm, 25, 6, allow),
            (0x12345678, 72, 6, allow),               # architecture inconnue : Docker décide
            # io_setup : refusé quel que soit l'argument, sur chaque ABI.
            (x86_64, 206, 0, nosys), (x86_64, 0x40000000 | 543, 0, nosys),
            (aarch64, 0, 0, nosys), (i386, 245, 0, nosys), (arm, 243, 0, nosys),
            (x86_64, 207, 0, allow), (x86_64, 209, 0, allow),   # io_destroy, io_submit : sans contexte
            (aarch64, 1, 0, allow), (i386, 243, 0, allow),       # 243 n'est io_setup qu'en arm
        ]
        for arch, nr, cmd, expected in cases:
            self.assertEqual(run_bpf(program, arch, nr, cmd), expected, (hex(arch), nr, cmd))

    @unittest.skipUnless(sys.platform.startswith("linux"), "seccomp : Linux ; couvert en CI")
    def test_student_filter_really_refuses_record_locks_and_aio(self):
        import fcntl
        with tempfile.TemporaryDirectory() as d:
            target = os.path.join(d, "verrou")
            pid = os.fork()
            if pid == 0:   # pragma: no cover — processus fils
                status = 1
                try:
                    supervisor.install_student_filter()
                    fd = os.open(target, os.O_RDWR | os.O_CREAT, 0o600)
                    try:
                        fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        status = 2          # verrou posé : le filtre ne tient pas
                    except OSError as e:
                        if e.errno == 37:
                            fcntl.flock(fd, fcntl.LOCK_EX)   # flock reste permis
                            status = 0
                    # io_setup (206 sur x86_64, 0 sur aarch64) : ENOSYS.
                    import ctypes
                    import platform
                    libc = ctypes.CDLL(None, use_errno=True)
                    context = ctypes.c_ulong(0)
                    number = {"x86_64": 206, "aarch64": 0}.get(platform.machine())
                    if number is not None and status == 0:
                        refused = libc.syscall(number, 1, ctypes.byref(context)) == -1
                        status = 0 if refused and ctypes.get_errno() == 38 else 3
                finally:
                    os._exit(status)
            _, status = os.waitpid(pid, 0)
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)


    def test_code_depths_is_linear(self):
        # Chaque `r` tentait une chaîne brute sur une COPIE du reste du texte : quadratique, 6 s
        # pour 100 000 caractères de code soumis, refaites à chaque cas. Mesuré par un RAPPORT
        # (growth_ratio, indépendant de la vitesse et de la charge de la machine). 32 × 10 000 :
        # sous 16 boucles CPU, l'ancien code (0d975e01^) donnait 19,1 ; il ne donnait que 4,9 à
        # 32 × 5 000, 7,7 à 32 × 8 000 et ~5 à 9 × 22 000, trop près du seuil. Code actuel 0,5
        # à 1,1.
        ratio = growth_ratio(supervisor.code_depths,
                             lambda size: ("r" * size + "{" + "R" * size,), 10_000, 320_000)
        self.assertLess(ratio, 4, "code_depths n'est plus linéaire (rapport %.1f)" % ratio)
        depths = supervisor.code_depths("r" * 50_000 + "{" + "R" * 50_000)
        self.assertEqual((depths[49_999], depths[50_000], depths[-1]), (0, 0, 1))
        # L'accolade DANS la chaîne brute ne compte pas ; celle d'après, si.
        self.assertEqual(supervisor.code_depths('r#"{"# {x}'), [0] * 8 + [1, 0])
        self.assertEqual(supervisor.code_depths('R"({)" {x}'), [0] * 8 + [1, 0])

    def test_closings_is_linear(self):
        # _closings est MÉMOÏSÉ : growth_ratio répète des textes identiques, et les tests
        # d'extraction (qui le préchauffent parfois exprès) ne mesuraient que le cache. Le corps
        # est mesuré ici sans lui (__wrapped__) ; un `if i not in liste` dans la boucle par
        # profondeur portait l'extraction C++/Rust à 13 s pour 90 Ko sans qu'aucun test rougisse.
        ratio = growth_ratio(supervisor._closings.__wrapped__,
                             lambda size: ("{}" * size,), 2_000, 64_000)
        self.assertLess(ratio, 4, "_closings n'est plus linéaire (rapport %.1f)" % ratio)
        depths, by_level = supervisor._closings.__wrapped__("{{}}{}")
        self.assertEqual(({0: [3, 5], 1: [2]}, [0, 1, 1, 0, 0, 0]), (by_level, depths))

    def test_student_uid_range_keeps_both_uids_under_2_31(self):
        low, high = supervisor.STUDENT_UID_RANGE
        self.assertGreaterEqual(low, 1 << 24)          # au-dessus des sous-UID usuels
        self.assertLess(high - 1 + 1, 1 << 31)          # dernier UID étudiant + 1 (noteur)
        self.assertGreater(high - low, 10 ** 9)         # collision entre conteneurs ~ 10⁻⁸


class StudentBuildMemoTest(unittest.TestCase):
    """La compilation du code soumis n'est faite qu'UNE fois par job (capacité)."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.saved_state = supervisor.EXIT_STATE
        supervisor.STUDENT_BUILDS.clear()
        supervisor.EVENTS.clear()
        # Artefacts gardés sous le dossier du test ; chown remplacé (non-root, ou Windows).
        self.owners = []
        record = lambda target, uid, gid: self.owners.append((uid, gid))
        self.patches = [
            unittest.mock.patch.object(supervisor, "STUDENT_BUILD_CACHE",
                                       os.path.join(self.root, "etu_compilations")),
            unittest.mock.patch.object(supervisor.os, "fchown", record, create=True),
            unittest.mock.patch.object(supervisor.os, "chown", record, create=True),
            unittest.mock.patch.object(supervisor.os, "fchmod", lambda fd, mode: None,
                                       create=True)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        supervisor.EXIT_STATE = self.saved_state
        supervisor.STUDENT_BUILDS.clear()
        supervisor.EVENTS.clear()
        shutil.rmtree(self.root, ignore_errors=True)

    def reset(self):
        supervisor.STUDENT_BUILDS.clear()
        supervisor.EVENTS.clear()
        shutil.rmtree(os.path.join(self.root, "cases"), ignore_errors=True)
        shutil.rmtree(supervisor.STUDENT_BUILD_CACHE, ignore_errors=True)

    def case(self, index, source="fn doubler() {}"):
        """Dossier d'un cas avec sa source étudiante ; rend (dossier, source, sorties)."""
        case_dir = os.path.join(self.root, "cases", str(index))
        os.makedirs(os.path.join(case_dir, "etu_build", "classes"), exist_ok=True)
        path = os.path.join(case_dir, "etu_build", "etu.rs")
        with open(path, "w", encoding="utf-8") as f:
            f.write(source)
        supervisor.EXIT_STATE = supervisor.ExitState(index)
        return case_dir, path, (os.path.join(case_dir, "cc.out"), os.path.join(case_dir, "cc.err"))

    @staticmethod
    def artifact(case_dir, as_dir=False):
        return os.path.join(case_dir, "etu_build", "classes" if as_dir else "etu_bin")

    def compile(self, case_dir, path, outputs, as_dir=False):
        cmd = ["rustc", path, "-o", self.artifact(case_dir, as_dir)]
        env = {"HOME": os.path.join(case_dir, "etu_build", "home"), "LANG": "C.UTF-8"}
        return supervisor.compile_student(cmd, os.path.join(case_dir, "etu_build"), env,
                                          case_dir, [path], *outputs,
                                          self.artifact(case_dir, as_dir))

    def fake_run(self, result, err_text="erreur: inconnue", lost=False, products=None):
        """run_proc simulé. `products` : {chemin relatif à l'artefact: octets} écrits si réussite
        (clé "" = l'artefact est un fichier)."""
        calls = []

        def run(cmd, cwd, env, timeout_s, out_path, err_path, preexec, stdin_path=None):
            calls.append(cmd)
            with open(err_path, "w", encoding="utf-8") as f:
                f.write(err_text)
            with open(out_path, "w", encoding="utf-8") as f:
                f.write("sortie standard")
            for rel, data in (products or {}).items():
                target = os.path.join(cmd[-1], rel) if rel else cmd[-1]
                with open(target, "wb") as f:
                    f.write(data)
            if lost:
                supervisor.EXIT_STATE.lost = True
            return result
        return calls, run

    def test_key_ignores_the_case_directory_only(self):
        first, path_1, _ = self.case(1)
        second, path_2, _ = self.case(10)
        third, path_3, _ = self.case(2, "fn doubler() { autre }")

        def key(case_dir, path, cmd_extra=(), cwd=None):
            return supervisor.student_build_key(
                ["rustc", path] + list(cmd_extra), cwd or os.path.join(case_dir, "etu_build"),
                {"HOME": os.path.join(case_dir, "home")}, [path], case_dir)
        self.assertEqual(key(first, path_1), key(second, path_2))     # /cases/1 vs /cases/10
        # Dossier de travail = le dossier du cas lui-même (javac) : neutralisé aussi.
        self.assertEqual(key(first, path_1, cwd=first), key(second, path_2, cwd=second))
        self.assertNotEqual(key(first, path_1), key(third, path_3))   # autres octets
        self.assertNotEqual(key(first, path_1), key(first, path_1, ["-O"]))

    def test_compiler_failure_is_replayed_from_the_second_case(self):
        calls, run = self.fake_run((1, False))
        with unittest.mock.patch.object(supervisor, "run_proc", run):
            self.assertEqual(self.compile(*self.case(1)), (1, False))
            second = self.case(2)
            self.assertEqual(self.compile(*second), (1, False))
        self.assertEqual(len(calls), 1)                               # une seule compilation
        self.assertEqual(supervisor.read_capped(second[2][1]), "erreur: inconnue")
        self.assertEqual(supervisor.read_capped(second[2][0]), "sortie standard")
        self.assertFalse(supervisor.EXIT_STATE.expired or supervisor.EXIT_STATE.killed_by_signal)
        self.assertEqual([e["type"] for e in supervisor.EVENTS], ["echec_compilation_rejoue"])

    def test_inconclusive_failure_is_replayed_once_seen_twice(self):
        # Délai dépassé ou compilateur tué : peut venir de l'hôte (machine chargée, cache Go
        # froid). Le 2e cas recompile ; le 3e rejoue, avec la même cause non concluante.
        for result, killed in (((None, True), False), ((-9, False), True)):
            with self.subTest(result=result):
                self.reset()
                calls, run = self.fake_run(result)
                with unittest.mock.patch.object(supervisor, "run_proc", run):
                    for index in (1, 2, 3):
                        self.assertEqual(self.compile(*self.case(index)), result)
                self.assertEqual(len(calls), 2)
                state = supervisor.EXIT_STATE                          # celle du 3e cas
                self.assertEqual(state.expired, result[1])
                self.assertEqual(state.killed_by_signal, killed)
                self.assertEqual([e["type"] for e in supervisor.EVENTS],
                                 ["echec_compilation_rejoue"])

    def test_worker_killed_under_a_surviving_driver_is_inconclusive(self):
        # gcc → cc1 et go build → compile : l'OOM tue le TRAVAILLEUR, le pilote survit et sort
        # en 1, comme pour un vrai diagnostic. Seul le compteur d'OOM du cgroup le dit (le stderr
        # est celui du code soumis, qui peut en imprimer la signature) : la compilation devient
        # non concluante — rejouée une fois constatée deux fois, cause marquée « tuée ».
        killed_stderr = "gcc: fatal error: Killed signal terminated program cc1\ncompilation terminated.\n"
        counter = iter(range(100))
        calls, run = self.fake_run((1, False), err_text=killed_stderr)
        with unittest.mock.patch.object(supervisor, "run_proc", run), \
                unittest.mock.patch.object(supervisor, "oom_kills", lambda: next(counter)):
            for index in (1, 2, 3):
                self.assertEqual(self.compile(*self.case(index)), (1, False))
                self.assertTrue(supervisor.EXIT_STATE.killed_by_signal)
        self.assertEqual(len(calls), 2)
        # La MÊME signature sans OOM du conteneur (forgée par le code soumis, cf. tool_killed) :
        # un échec ordinaire, concluant, rejoué dès le 2e cas.
        self.reset()
        calls, run = self.fake_run((1, False), err_text=killed_stderr)
        with unittest.mock.patch.object(supervisor, "run_proc", run), \
                unittest.mock.patch.object(supervisor, "oom_kills", lambda: 4):
            for index in (1, 2, 3):
                self.assertEqual(self.compile(*self.case(index)), (1, False))
                self.assertFalse(supervisor.EXIT_STATE.killed_by_signal)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("tool_killed(", inspect.getsource(supervisor.compile_student))

    def test_success_is_replayed_by_copying_the_artifact(self):
        for as_dir, products in ((False, {"": b"\x7fELF binaire"}),
                                 (True, {"Solution.class": b"\xca\xfe1",
                                         "Solution$Rect.class": b"\xca\xfe2"})):
            with self.subTest(as_dir=as_dir):
                self.reset()
                self.owners.clear()
                calls, run = self.fake_run((0, False), err_text="avertissement", products=products)
                with unittest.mock.patch.object(supervisor, "run_proc", run):
                    self.assertEqual(self.compile(*self.case(1), as_dir=as_dir), (0, False))
                    second = self.case(2)
                    self.assertEqual(self.compile(*second, as_dir=as_dir), (0, False))
                self.assertEqual(len(calls), 1)
                for rel, data in products.items():
                    target = self.artifact(second[0], as_dir)
                    with open(os.path.join(target, rel) if rel else target, "rb") as f:
                        self.assertEqual(f.read(), data)
                # Rendu à l'étudiant, comme s'il venait de compiler.
                self.assertEqual(set(self.owners),
                                 {(supervisor.STUDENT_UID, supervisor.STUDENT_GID)})
                self.assertEqual(len(self.owners), len(products))
                self.assertEqual(supervisor.read_capped(second[2][1]), "avertissement")
                self.assertEqual([e["type"] for e in supervisor.EVENTS], ["compilation_rejouee"])

    def test_oversized_artifact_lost_output_and_new_source_compile_again(self):
        big = {"": b"x" * 64}
        for label, kwargs, source_2 in (
                ("trop gros", {"result": (0, False), "products": big}, None),
                ("sortie perdue", {"result": (1, False), "lost": True}, None),
                ("autre source", {"result": (1, False)}, "fn doubler() { 2 }")):
            with self.subTest(label), unittest.mock.patch.object(
                    supervisor, "STUDENT_ARTIFACT_CAP", 32):
                self.reset()
                calls, run = self.fake_run(**kwargs)
                with unittest.mock.patch.object(supervisor, "run_proc", run):
                    self.compile(*self.case(1))
                    self.compile(*(self.case(2, source_2) if source_2 else self.case(2)))
                self.assertEqual(len(calls), 2)
                self.assertEqual(supervisor.EVENTS, [])

    def test_artifact_with_too_many_files_is_not_kept(self):
        target = os.path.join(self.root, "classes")
        os.makedirs(target)
        for index in range(3):
            with open(os.path.join(target, "C%d.class" % index), "wb") as f:
                f.write(b"c")
        with unittest.mock.patch.object(supervisor, "STUDENT_ARTIFACT_MAX_FILES", 3):
            self.assertEqual(len(supervisor.artifact_files(target)), 3)
        with unittest.mock.patch.object(supervisor, "STUDENT_ARTIFACT_MAX_FILES", 2):
            self.assertIsNone(supervisor.artifact_files(target))

    def test_failure_after_a_known_success_keeps_the_success(self):
        # La restauration échoue (tmpfs plein), la recompilation aussi : pour des entrées
        # identiques, c'est l'environnement — les cas suivants rejouent toujours la réussite.
        outcomes = [(0, False), (1, False)]
        calls = []

        def run(cmd, cwd, env, timeout_s, out_path, err_path, preexec, stdin_path=None):
            calls.append(cmd)
            for path in (out_path, err_path):
                open(path, "w").close()
            result = outcomes[min(len(calls), len(outcomes)) - 1]
            if result == (0, False):
                with open(cmd[-1], "wb") as f:
                    f.write(b"binaire")
            return result
        restores = iter([False, True])
        with unittest.mock.patch.object(supervisor, "run_proc", run):
            self.compile(*self.case(1))
            with unittest.mock.patch.object(supervisor, "restore_artifact",
                                            lambda artifact, path: next(restores)):
                self.assertEqual(self.compile(*self.case(2)), (1, False))   # restauration ratée
                self.assertEqual(self.compile(*self.case(3)), (0, False))   # réussite rejouée
        self.assertEqual(len(calls), 2)

    @unittest.skipUnless(os.name == "posix", "liens symboliques : POSIX")
    def test_artifact_with_a_link_is_not_kept(self):
        target = os.path.join(self.root, "classes")
        os.makedirs(target)
        with open(os.path.join(target, "A.class"), "wb") as f:
            f.write(b"a")
        self.assertEqual(supervisor.artifact_files(target), ["A.class"])
        os.symlink("/etc/passwd", os.path.join(target, "B.class"))
        self.assertIsNone(supervisor.artifact_files(target))
        os.symlink("/etc/passwd", os.path.join(self.root, "lien"))
        self.assertIsNone(supervisor.artifact_files(os.path.join(self.root, "lien")))

    def test_every_compiled_runner_builds_student_code_through_the_memo(self):
        # Garde de structure (le cas d'intégration le prouve langage par langage) : un runner
        # qui lancerait la compilation étudiante directement par run_proc échapperait au rejeu.
        # En C/C++, preexec_student_compile ne sert plus qu'à nm, sur le binaire déjà compilé.
        for runner in (supervisor.run_java_rpc, supervisor.run_csharp_rpc, supervisor.run_rust_rpc,
                       supervisor.run_c_rpc, supervisor.run_go_rpc):
            with self.subTest(runner=runner.__name__):
                source = runner_source(runner)
                self.assertIn("compile_student(", source)
                if runner is supervisor.run_csharp_rpc:
                    # Une seule fois hors compilation : l'inventaire `--api` du serveur compilé.
                    self.assertEqual(1, source.count("preexec_student_compile"))
                    self.assertLess(source.index('"--api"'), source.index("preexec_student_compile"))
                elif runner is supervisor.run_go_rpc:
                    # Une seule fois hors compilation : l'inventaire go/types `--api` (go_api).
                    self.assertEqual(1, source.count("preexec_student_compile"))
                    self.assertLess(source.index('"--api"'), source.index("preexec_student_compile"))
                elif runner is not supervisor.run_c_rpc:
                    self.assertNotIn("preexec_student_compile", source)


class SubmittedCodeStageTest(unittest.TestCase):
    """La ligne témoin sépare, pour execution-service, une mort du superviseur pendant sa propre
    mise en place (panne de plateforme, non comptée) d'une mort une fois le code soumis pris en
    charge (comptée « sans verdict »). Elle doit donc partir AVANT tout traitement du code soumis,
    et APRÈS les seules sorties d'erreur de plateforme."""

    def test_the_stage_line_goes_to_stderr_flushed(self):
        err = io.StringIO()
        with unittest.mock.patch.object(supervisor.sys, "stderr", err):
            supervisor.announce_submitted_code_stage()
        self.assertEqual(err.getvalue(), supervisor.SUBMITTED_CODE_STAGE + "\n")

    def assert_announced_between(self, function, platform_error, first_submitted_code_step):
        source = inspect.getsource(function)
        announce = source.index("announce_submitted_code_stage()")
        self.assertEqual(source.count("announce_submitted_code_stage()"), 1)
        self.assertLess(source.index(platform_error), announce)
        self.assertLess(announce, source.index(first_submitted_code_step))
        # Le filtre étudiant est sondé AVANT la ligne témoin : absent, c'est une panne de
        # plateforme (erreur JSON, « indisponible »), pas un code soumis noté 0.
        probe = source.index("student_filter_available()")
        self.assertLess(probe, announce)
        self.assertLess(probe, source.index("STUDENT_FILTER_UNAVAILABLE"))
        self.assertLess(source.index("STUDENT_FILTER_UNAVAILABLE"), announce)

    def test_filter_probe_child_is_an_oom_victim(self):
        # Le fils de sonde, lancé par le PID 1 à -1000, passe par mark_oom_victim comme tout
        # processus du superviseur ; un échec de celle-ci ne change pas le verdict de la sonde.
        source = inspect.getsource(supervisor.student_filter_available)
        fork = source.index("os.fork()")
        self.assertLess(fork, source.index("mark_oom_victim()"))
        self.assertLess(source.index("mark_oom_victim()"), source.index("_STUDENT_FILTER\n"))
        if hasattr(os, "fork") and sys.platform.startswith("linux"):
            with unittest.mock.patch.object(supervisor, "mark_oom_victim",
                                            side_effect=OSError("refusé")):
                self.assertTrue(supervisor.student_filter_available())

    def test_filter_probe_fails_without_a_prepared_filter(self):
        with unittest.mock.patch.object(supervisor, "_STUDENT_FILTER", None):
            self.assertFalse(supervisor.student_filter_available())

    @unittest.skipUnless(hasattr(os, "fork") and sys.platform.startswith("linux"),
                         "fork + seccomp : Linux seulement")
    def test_filter_probe_reports_what_the_child_saw(self):
        # Filtre réel : il se pose (le fils sort en 0). prctl qui échoue : le fils sort en 1. Le
        # processus de test lui-même n'est jamais filtré, tout se passe dans le fils.
        self.assertTrue(supervisor.student_filter_available())
        failing = (lambda *a: -1, 0, None)
        with unittest.mock.patch.object(supervisor, "_STUDENT_FILTER", failing):
            self.assertFalse(supervisor.student_filter_available())
        raising = (unittest.mock.Mock(side_effect=OSError("refusé")), 0, None)
        with unittest.mock.patch.object(supervisor, "_STUDENT_FILTER", raising):
            self.assertFalse(supervisor.student_filter_available())

    def test_grading_mode_announces_after_setup_and_before_the_cases(self):
        self.assert_announced_between(supervisor.main, "langage non pris en charge",
                                      "for case in order:")
        source = inspect.getsource(supervisor.main)
        announce = source.index("announce_submitted_code_stage()")
        # APRÈS toute la mise en place de la plateforme, qui n'exécute aucun code soumis : la
        # recopie des dossiers de cas lève exprès une OSError (panne de plateforme) si un
        # original reste en place. Annoncée avant, cette panne tuait le superviseur après la
        # ligne témoin : « sans verdict », comptée contre l'étudiant.
        for setup in ("hide_case_dirs(cases)", "substitute_placeholders(",
                      'lock_src_dir(case_dir_of(case["index"]))', "reset_go_student_dirs()",
                      "grader_fs_ready()", "rng.shuffle(order)"):
            with self.subTest(setup=setup):
                self.assertLess(source.index(setup), announce)
        # ... et AVANT le premier cas : sa compilation est déjà du code soumis.
        self.assertLess(announce, source.index("execute_case("))

    def test_grading_mode_setup_failure_is_not_announced(self):
        # Comportement, pas seulement l'ordre du texte : une OSError de hide_case_dirs tue
        # main() sans que la ligne témoin soit partie.
        announced = []
        with tempfile.TemporaryDirectory() as box:
            with open(os.path.join(box, "job.json"), "w", encoding="utf-8") as f:
                json.dump({"language": "c", "timeout_ms": 1000,
                           "cases": [{"index": 0, "name": "a"}]}, f)

            def hide(cases):
                raise OSError("dossier de cas d'origine non supprimé")

            patches = {"BOX": box, "randomize_student_uid": lambda: None,
                       "wait_for_files": lambda: True, "student_filter_available": lambda: True,
                       "announce_submitted_code_stage": lambda: announced.append(True),
                       "grader_fs_ready": lambda: None, "hide_case_dirs": hide}
            with unittest.mock.patch.multiple(supervisor, **patches), \
                    unittest.mock.patch.object(supervisor.os, "chown", lambda *a, **k: None,
                                               create=True):
                with self.assertRaises(OSError):
                    supervisor.main()
        self.assertEqual([], announced)

    def test_exec_mode_announces_after_setup_and_before_running_anything(self):
        self.assert_announced_between(supervisor.exec_main, "runtime non pris en charge",
                                      "exec_env(")


# Code C++ soumis et son inventaire RÉEL, tel que cpp_api.py --api le rend dans l'image C
# (libclang 19) : les générateurs C++ (cpp_grader_source, cpp_server_source) sont testés dessus.
CPP_SRC = """#include <string>
#include <stdexcept>
struct Rect { int l; Rect(int l) : l(l) {} int aire(int k) const { return l * k; } virtual ~Rect() {} };
struct Carre : Rect { Carre() : Rect(2) {} };
double f(double x) { return x; }
int what() { return 1; }
"""
CPP_INV = json.loads('{"errors": [], "types": [{"usr": "c:@S@Rect", "name": "Rect", "ns": [], "outer": null, "kind": "struct", "tparams": [], "bases": [], "ctors": [{"params": [["int", false]], "copy": false, "move": false, "explicit": false}], "methods": [{"name": "aire", "ret": "int", "params": [["int", false]], "tparams": [], "variadic": false, "static": false, "const": true, "virtual": false, "conversion": false, "explicit": false}], "fields": [{"name": "l", "type": "int", "const": false}], "abstract": false, "final": false, "polymorphic": true, "deleted": [], "has_user_ctor": true}, {"usr": "c:@S@Carre", "name": "Carre", "ns": [], "outer": null, "kind": "struct", "tparams": [], "bases": [[["t", "c:@S@Rect", []], "public", false]], "ctors": [{"params": [], "copy": false, "move": false, "explicit": false}], "methods": [], "fields": [], "abstract": false, "final": false, "polymorphic": false, "deleted": [], "has_user_ctor": true}], "functions": [{"name": "f", "ret": "double", "params": [["double", false]], "tparams": [], "variadic": false, "ns": [], "defined": true}, {"name": "what", "ret": "int", "params": [], "tparams": [], "variadic": false, "ns": [], "defined": true}], "usings": [], "std_exceptions": ["domain_error", "invalid_argument", "length_error", "logic_error", "out_of_range", "overflow_error", "range_error", "runtime_error", "underflow_error"], "top_names": ["Rect", "Carre", "f", "what"], "top_types": ["Rect", "Carre"]}')


def cpp_model(inventory=None):
    return supervisor.CppModel(json.loads(json.dumps(inventory or CPP_INV)))


def runner_source(runner):
    """Source d'un runner compilé, AVEC celle de sa tentative par source d'API (c_rpc_attempt…) :
    depuis #116 (API de l'énoncé), le corps de la notation vit dans cette tentative."""
    attempts = {"run_c_rpc": "c_rpc_pair", "run_rust_rpc": "rust_rpc_attempt"}
    source = inspect.getsource(runner)
    name = attempts.get(getattr(runner, "__name__", ""))
    return source + ("\n" + inspect.getsource(getattr(supervisor, name)) if name else "")


def growth_ratio(function, prepare, small, large, rounds=3):
    """Coût de `function` sur une entrée de taille `large`, rapporté à celui de `large // small`
    appels sur des entrées de taille `small` (entrées préparées hors chronomètre). Les deux
    mesures durent à peu près autant et alternent : la charge de la machine les gonfle pareil
    (revue #246 — comparer 2 ms à 60 ms faisait monter le rapport sous charge, seul le grand
    échantillon étant préempté). Environ 1 en linéaire, `large // small` en quadratique."""
    repeats = large // small
    best_small = best_large = float("inf")
    for _ in range(rounds):
        inputs = [prepare(small) for _ in range(repeats)]
        started = time.perf_counter()
        for args in inputs:
            function(*args)
        best_small = min(best_small, time.perf_counter() - started)
        args = prepare(large)
        started = time.perf_counter()
        function(*args)
        best_large = min(best_large, time.perf_counter() - started)
    return best_large / best_small


class ExtractionBoundsTest(unittest.TestCase):
    """Revue #246 : l'extraction et la génération tournent dans le superviseur, à chaque cas,
    avant toute compilation et hors de tout délai — conteneur à 1 Go, superviseur à
    oom_score_adj -1000. Une forme du code soumis (≤ 100 000 caractères) qui y explose en temps
    ou en mémoire donnait un 502 « sans verdict » provoqué par l'étudiant. Les coûts sont mesurés
    par RAPPORT (growth_ratio : une entrée k fois plus grande contre k petites, k = 9 à 32 ;
    environ 1 en linéaire, jusqu'à k en quadratique), indépendamment de la vitesse et de la
    charge de la machine : seuil 4, et des tailles choisies pour que, sous 16 boucles CPU,
    l'ancien code quadratique le dépasse d'au moins deux fois (8,5 à 16,3 mesurés) quand le code
    actuel reste entre 0,6 et 2,4 (mesures en commentaire des tests concernés). Les
    expansions sont bornées et refusées avec un message (SubmissionRefused), jamais un faux
    verdict."""


    def test_cs_strip_comments_is_linear(self):
        # Chaque `#` relisait sa ligne depuis le début pour savoir s'il ouvre une directive :
        # 3 s par cas pour `a` suivi de 99 999 `#`.
        # 32 × 20 000 : la part quadratique de l'ancien code (des copies en C) est petite devant
        # le parcours en Python. Sous 16 boucles CPU : ancien code 12,2 (4,7 à 9 × 11 000 et 5,1 à
        # 16 × 20 000, trop près du seuil) ; code actuel 0,74 à 0,90.
        ratio = growth_ratio(supervisor.cs_strip_comments, lambda n: ("a" + "#" * n,),
                             20_000, 640_000)
        self.assertLess(ratio, 4, "cs_strip_comments quadratique (rapport %.1f)" % ratio)
        # Directive seulement en tête de ligne (blancs admis), lue dans le texte ORIGINAL : un
        # `#` après du code, ou après un commentaire sur la même ligne, n'en ouvre pas.
        self.assertEqual("a #b\n" + " " * 16 + "\nint x;",
                         supervisor.cs_strip_comments("a #b\n  #region l'aide\nint x;"))
        self.assertEqual("        #x; \nint y;",
                         supervisor.cs_strip_comments("/* c */ #x; \nint y;"))
        self.assertEqual("  \n   #x\n" + " " * 7 + "\nint w;",
                         supervisor.cs_strip_comments("/*\n*/ #x\n  #if A\nint w;"))


    def test_field_copies_are_bounded(self):
        # Chaque méthode et chaque constructeur relayés recopient tous les champs : 7 000 champs
        # et 1 200 méthodes dépassaient 1,7 Go en Go, 3,7 Go en Rust.
        def rust(fields, methods):
            return "struct S { %s }\nimpl S {\n%s}\n" % (
                " ".join("f%d: i32," % k for k in range(fields)),
                "".join("fn m%d(&self) -> i32 { 0 }\n" % k for k in range(methods)))
        bound = supervisor.MAX_FIELD_COPIES
        fields = 100
        fits = bound // fields - 1           # méthodes + 1 (le littéral) : juste sous la borne
        self.assertEqual(1, len(supervisor.rust_object_api(supervisor.blank_code(rust(fields, fits - 1), rust=True))))
        with self.assertRaises(supervisor.SubmissionRefused):
            supervisor.rust_object_api(supervisor.blank_code(rust(fields, fits + 1), rust=True))
        # Un type à poignée (sans capture de champs) ne recopie rien.
        supervisor.check_field_copies([("S", [], [("int", "m", [])] * 1_000)], {})


    # --- Paramètres RELAYÉS : les bornes d'héritage comptent des méthodes, pas leurs paramètres.
    # Une méthode de 4 000 paramètres héritée par 2 500 classes faisait un serveur C++ de 768 M
    # caractères (3,6 Go). La borne porte sur l'API FINALE de chaque runner, avant génération.

    def assert_runner_checks_before(self, runner, *generators):
        source = runner_source(runner)
        self.assertIn("check_relayed_params(", source)
        for generator in generators:
            self.assertLess(source.index("check_relayed_params("), source.index(generator),
                            "%s : borne après %s" % (runner.__name__, generator))

    def test_relayed_params_counts_every_shape(self):
        self.assertEqual(0, supervisor.relayed_params())
        self.assertEqual(9, supervisor.relayed_params(
            [("int", "f", ["int", "int"])],
            [("R", [["int"], []], [("int", "m", ["int", "int"])]),          # C++, Java
             ("G", [("NewG", ["int"], False)], [("int", "m", ["int"])]),     # Go
             ("U", [("new", ["i32", "i32"])], [])]))                        # Rust
        # 20 000 au plus : le noteur Rust (toute l'API) de 99 000 paramètres était tué par l'OOM
        # à 1,09 Go (1 CPU, 1 Go) — une compilation du noteur tuée est « interrompue », sans note,
        # et ne doit pas être provocable ; à 20 000, 2,5 s et 392 Mo.
        self.assertLessEqual(supervisor.MAX_RELAYED_PARAMS, 20_000)
        supervisor.check_relayed_params([("int", "f", ["int"] * supervisor.MAX_RELAYED_PARAMS)])
        with self.assertRaises(supervisor.SubmissionRefused) as raised:
            supervisor.check_relayed_params([("int", "f", ["int"])] * 2,
                                            extra=supervisor.MAX_RELAYED_PARAMS - 1)
        self.assertIn(str(supervisor.MAX_RELAYED_PARAMS), str(raised.exception))


    def test_relayed_params_bounded_rust_trait_default(self):
        params = ", ".join("a%d: i32" % i for i in range(4_000))
        def source(impls):
            return ("trait T {\n fn d(&self, %s) -> i32 { 0 }\n}\n" % params + "".join(
                "struct U%d;\nimpl T for U%d {}\n" % (k, k) for k in range(impls)))
        ex = supervisor.blank_code(source(600), rust=True)
        api = supervisor.rust_object_api(ex)
        self.assertEqual(600, len(api))
        with self.assertRaises(supervisor.SubmissionRefused):
            supervisor.check_relayed_params(supervisor.rust_signatures(ex), api)
        self.assert_runner_checks_before(supervisor.run_rust_rpc, "rust_server_source(",
                                         "rust_grader_source(")
        # La liste de paramètres d'une méthode par défaut est lue UNE fois, pas à chaque `impl`
        # qui la reçoit (n paramètres reportés sur m types coûtaient n × m découpages).
        with unittest.mock.patch.object(supervisor, "_rust_param_types",
                                        wraps=supervisor._rust_param_types) as parse:
            self.assertEqual(600, len(supervisor.rust_object_api(ex)))
        self.assertEqual(1, parse.call_count)


    def test_relayed_params_bounded_csharp_and_java(self):
        # C# : constructeurs, arités réduites comprises (3 + 2 + 1 paramètres, trois entrées), et
        # implémentations d'interface recopiées dans CHAQUE classe qui l'implémente.
        model = supervisor.cs_api_model("\n".join([
            "T\t1\tclass\t\t\tR\t-\t\t-\t@2\t-", "C\t1\t10\tint int= int=",
            "T\t2\tinterface\ta\t\tI\t-\t\t-\t\t-", "M\t2\t11\ta\tF\t\tint\tint int\t-",
            "T\t3\tclass\t\t\tD\t-\t\t@1\t@2\t-"]))
        self.assertEqual((3 + 1 + 1 + 1 + 1, 6 + 2 + 2 + 2 + 2), supervisor.cs_model_size(model))
        # Méthode d'interface à paramètre optionnel : chaque arité réduite a son implémentation
        # explicite dans chaque classe (explicit_impls), comptée comme une entrée : les membres
        # de I, son relais MooditImpl, et l'implémentation recopiée dans D (2 arités chacun).
        optional = supervisor.cs_api_model("\n".join([
            "T\t2\tinterface\ta\t\tI\t-\t\t-\t\t-", "M\t2\t11\ta\tF\t\tint\tint int=\t-",
            "T\t3\tclass\t\t\tD\t-\t\t-\t@2\t-"]))
        self.assertEqual((2 + 2 + 2, 3 + 3 + 3), supervisor.cs_model_size(optional))
        # Sur l'API finale, avant la génération du noteur : canaris et cas réels ensemble.
        self.assert_runner_checks_before(supervisor.run_csharp_rpc, "cs_grader_source(")
        self.assert_runner_checks_before(supervisor.run_java_rpc, "java_stub_file(",
                                         "java_grader_source(")


    def test_field_copies_bound_keeps_go_grader_small(self):
        # 13 600 copies de champs (2 731 méthodes à récepteur pointeur, 5 champs) : noteur Go de
        # 495 Mo à la compilation. 20 000 copies admises rendaient l'OOM du conteneur possible.
        self.assertLessEqual(supervisor.MAX_FIELD_COPIES, 5_000)


class PlatformInterruptionTest(unittest.TestCase):
    """Revue #246 : une compilation du NOTEUR expirée ou tuée, un inventaire javap ou une sonde
    des noms réservés expirés arrivaient à execution-service comme des verdicts ordinaires
    (passed=false) : un 0 définitif que personne ne pouvait rejouer. Ces cas sont désormais
    INTERROMPUS (cause « interrompu ») : le job est « incomplet », execution-service en fait un
    « sans verdict » sur le chemin interne, et le « Tester » garde le message."""

    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.box, self.base_env = supervisor.BOX, supervisor.base_env
        self.runners = dict(supervisor.RUNNERS)
        supervisor.BOX = self.directory
        supervisor.base_env = lambda case_dir: {"HOME": self.directory, "TMPDIR": self.directory}

    def tearDown(self):
        supervisor.BOX, supervisor.base_env = self.box, self.base_env
        supervisor.RUNNERS.clear()
        supervisor.RUNNERS.update(self.runners)
        shutil.rmtree(self.directory, ignore_errors=True)

    def run_case(self, runner):
        supervisor.RUNNERS["Java"] = runner
        return supervisor.execute_case("Java", {"index": 0}, 10)[0]

    def test_platform_aborted_recognises_our_prefixes_only(self):
        aborted = supervisor.harness_build_failure(True, None, "contre le code soumis", "")
        self.assertTrue(supervisor.platform_aborted(aborted))
        self.assertTrue(supervisor.platform_aborted(supervisor.TOOL_ABORTED + " : javap"))
        self.assertFalse(supervisor.platform_aborted(
            supervisor.harness_build_failure(False, 1, "contre le code soumis", "CS0117")))
        self.assertFalse(supervisor.platform_aborted(
            "Échec de compilation :\n" + supervisor.HARNESS_BUILD_ABORTED))
        self.assertFalse(supervisor.platform_aborted(None))

    def test_aborted_harness_build_makes_the_job_incomplete(self):
        issue = self.run_case(lambda *a: (None, supervisor.harness_build_failure(
            False, -9, "contre le code soumis", "")))
        self.assertEqual("interrompu", issue.cause)
        self.assertTrue(supervisor.inconclusive(issue))
        self.assertTrue(supervisor.grading_incomplete([issue]))
        self.assertTrue(supervisor.job_incomplete("ok", [issue]))
        # Une falsification l'emporte toujours.
        self.assertFalse(supervisor.job_incomplete("incoherents", [issue]))
        self.assertFalse(supervisor.job_review("ok", [issue]))
        # Un vrai diagnostic du compilateur du noteur va à l'enseignant : ni 0 ni reprise.
        issue = self.run_case(lambda *a: (None, supervisor.harness_build_failure(
            False, 1, "contre le code soumis", "CS0117")))
        self.assertEqual("revoir", issue.cause)
        self.assertFalse(supervisor.grading_incomplete([issue]))
        self.assertTrue(supervisor.job_review("ok", [issue]))
        self.assertFalse(supervisor.job_review("incoherents", [issue]))

    def test_tool_aborted_exception_interrupts_the_case(self):
        def runner(*a):
            raise supervisor.ToolAborted(supervisor.TOOL_ABORTED + " : sonde")
        issue = self.run_case(runner)
        self.assertFalse(issue.passed)
        self.assertEqual("interrompu", issue.cause)
        self.assertTrue(supervisor.grading_incomplete([issue]))
        # L'inventaire javap expiré ou tué : son message (javap_aborted_message) commence par le
        # préfixe TOOL_ABORTED, donc le cas est interrompu et non noté 0.
        javap = supervisor.javap_aborted_message("Solution")
        self.assertTrue(supervisor.platform_aborted(javap))
        self.assertIn("javap", javap)
        self.assertIn("Solution", javap)

    def test_expired_reserved_name_probe_interrupts_instead_of_refusing(self):
        # Une sonde EXPIRÉE ne dit rien du nom : elle était comptée comme un refus (« nom
        # réservé » sur un nom innocent), et chacune avait le délai d'une compilation (90 s).
        timeouts = []
        def expired(cmd, cwd, env, timeout_s, *rest, **kwargs):
            timeouts.append(timeout_s)
            return None, True
        with unittest.mock.patch.object(supervisor, "run_proc", expired):
            with self.assertRaises(supervisor.ToolAborted) as raised:
                supervisor.c_reserved_names(["valeur"], "gcc", "-std=c17", self.directory, {})
        self.assertTrue(raised.exception.args[0].startswith(supervisor.TOOL_ABORTED))
        self.assertLessEqual(max(timeouts), supervisor.C_PROBE_BUDGET_S)
        # Une sonde TUÉE par un signal (OOM : code < 0) ne dit rien du nom non plus : lue comme
        # « ne compile pas », elle refusait un nom innocent.
        with unittest.mock.patch.object(supervisor, "run_proc", lambda *a, **k: (-9, False)):
            with self.assertRaises(supervisor.ToolAborted):
                supervisor.c_reserved_names(["valeur"], "gcc", "-std=c17", self.directory, {})
        # Une sonde terminée garde son sens : compile → pas réservé ; échoue → réservé.
        with unittest.mock.patch.object(supervisor, "run_proc", lambda *a, **k: (0, False)):
            self.assertEqual([], supervisor.c_reserved_names(["valeur"], "gcc", "-std=c17",
                                                             self.directory, {}))
        with unittest.mock.patch.object(supervisor, "run_proc", lambda *a, **k: (1, False)):
            self.assertEqual(["valeur"], supervisor.c_reserved_names(["valeur"], "gcc", "-std=c17",
                                                                     self.directory, {}))

    def test_java_class_count_is_bounded_before_javap(self):
        # 7 611 `class qXXX{}` (99 Ko) : javap expirait à chaque cas, canaris compris, et
        # l'expiration d'un outil est « interrompue » — tentative rejouée à volonté.
        bound = supervisor.JAVA_MAX_CLASSES
        self.assertLessEqual(bound, 256)
        self.assertIsNone(supervisor.java_class_count_refusal(bound))
        refusal = supervisor.java_class_count_refusal(bound + 1)
        self.assertIn(str(bound + 1), refusal)
        self.assertFalse(supervisor.platform_aborted(refusal))
        source = inspect.getsource(supervisor.run_java_rpc)
        self.assertLess(source.index("java_class_count_refusal("), source.index('["javap"'))

    def test_killed_javap_is_interrupted_not_graded(self):
        # javap TUÉ par un signal (code < 0) : seul `expired` était testé, et le cas tombait sur
        # « Aucune méthode statique ni objet exploitable » — un 0 qui accuse la réponse.
        # Le message rendu est javap_aborted_message (préfixe TOOL_ABORTED, vérifié par
        # test_tool_aborted_exception_interrupts_the_case), juste après la condition.
        source = inspect.getsource(supervisor.run_java_rpc)
        inventory = source[source.index('["javap"'):]
        condition = inventory.index("expired or (code is not None and code < 0)")
        message = inventory.index("return None, javap_aborted_message(klass)")
        self.assertLess(condition, message)
        self.assertEqual("", inventory[condition:message].split(":", 1)[1].strip())
        self.assertLess(message, inventory.index("Aucune méthode statique ni objet exploitable"))

    def test_java_package_refusal_reads_well(self):
        # Message lu par l'étudiant : accents, vouvoiement, « Exécuter » comme dans l'interface.
        message = supervisor.JAVA_PACKAGE_REFUSAL
        self.assertTrue(message.startswith("Retirez la ligne « package … ; » en tête du fichier"))
        for word in ("par défaut", "« Exécuter »"):
            self.assertIn(word, message)
        # « Exécuter » ne l'accepte PAS (java <Classe>.java à plat : « end of path to source file
        # does not match its package name ») : le message ne doit pas promettre le contraire.
        self.assertNotIn("accepte", message)
        self.assertIn("return None, JAVA_PACKAGE_REFUSAL", inspect.getsource(supervisor.run_java_rpc))

    def test_java_rpc_server_compile_abort_is_interrupted(self):
        # javac du SERVEUR RPC expiré ou tué : « Erreur interne du noteur » sans cause, donc un 0
        # définitif. Avec la borne de classes, le code soumis ne peut pas le pousser au délai.
        source = inspect.getsource(supervisor.run_java_rpc)
        server = source[source.index('"MooditServer.java")],'):]
        abort = server.index("TOOL_ABORTED")
        self.assertLess(server.index("expired or (code is not None and code < 0)"), abort)
        self.assertLess(abort, server.index('"Erreur interne du noteur (serveur RPC)"'))

    # Stderr RÉELS, relevés dans les images (travailleur tué par SIGKILL, puis par l'OOM d'un
    # conteneur à 150 Mo) : le pilote survit et sort en 1.
    GCC_KILLED = "gcc: fatal error: Killed signal terminated program cc1\ncompilation terminated.\n"
    GXX_KILLED = "g++: fatal error: Killed signal terminated program cc1plus\ncompilation terminated.\n"
    AS_KILLED = "gcc: fatal error: Killed signal terminated program as\ncompilation terminated.\n"
    GO_KILLED = "runtime: /usr/local/go/pkg/tool/linux_amd64/compile: signal: killed\n"
    RUST_LD_KILLED = ('error: linking with `cc` failed: exit status: 1\n  |\n'
                      '  = note: LC_ALL="C" PATH="/usr/local/cargo/bin" "cc" "-m64" "noteur.o"\n'
                      '  = note: collect2: fatal error: ld terminated with signal 9 [Killed]\n'
                      '          compilation terminated.\n\nerror: aborting due to 1 previous error\n')

    def test_tool_killed_reads_the_driver_signature(self):
        for stderr in (self.GCC_KILLED, self.GXX_KILLED, self.AS_KILLED, self.GO_KILLED,
                       "# moodit_noteur\nmoodit_noteur: /usr/local/go/pkg/tool/linux_amd64/compile: signal: killed\n",
                       "collect2: fatal error: ld terminated with signal 9 [Killed]\ncompilation terminated.\n",
                       # Éditeur de liens tué sous le noteur RUST (rustc → cc → collect2 → ld) :
                       # rustc sort en 1 et recopie le stderr du lieur derrière `= note:`.
                       self.RUST_LD_KILLED):
            with self.subTest(stderr=stderr):
                self.assertTrue(supervisor.tool_killed(1, stderr))
        self.assertTrue(supervisor.tool_killed(-9, ""))
        for stderr in ("noteur.c:3:1: error: expected ';' before '}' token\n",
                       "./noteur.go:4:2: undefined: Aire\n",
                       # La signature au milieu d'une ligne n'est pas celle du pilote.
                       "x.c:1:2: error: #error gcc: fatal error: Killed signal terminated program cc1\n",
                       "Killed signal terminated program cc1\n", ""):
            with self.subTest(stderr=stderr):
                self.assertFalse(supervisor.tool_killed(1, stderr))

    def test_killed_worker_aborts_the_grader_build(self):
        # Noteur C/C++/Go : sortie 1 et stderr du pilote — c'était « Le harnais ne compile pas »,
        # un 0 définitif, et le script de rejeu en faisait un BLOQUANT (--unpublish).
        for stderr in (self.GCC_KILLED, self.GXX_KILLED, self.GO_KILLED, self.RUST_LD_KILLED):
            with self.subTest(stderr=stderr):
                detail = supervisor.harness_build_failure(False, 1, "contre le code soumis", stderr)
                self.assertTrue(detail.startswith(supervisor.HARNESS_BUILD_ABORTED))
                self.assertTrue(supervisor.platform_aborted(detail))
        # Le stderr ENTIER est lu : la signature vient en dernier, après d'éventuels
        # avertissements ; le message, lui, reste tronqué.
        long_stderr = "noteur.c:1:1: warning: x\n" * 200 + self.GCC_KILLED
        self.assertTrue(supervisor.harness_build_failure(
            False, 1, "contre le code soumis", long_stderr).startswith(supervisor.HARNESS_BUILD_ABORTED))
        error = supervisor.harness_build_failure(False, 1, "contre le code soumis",
                                                 "noteur.c:3:1: error: y\n" * 200)
        self.assertTrue(error.startswith(supervisor.HARNESS_BUILD_ERROR))
        self.assertLessEqual(len(error), 1_600)

    def test_runners_give_the_whole_grader_stderr(self):
        # La signature du pilote vient en DERNIER : les cinq runners doivent passer le stderr
        # ENTIER du noteur à grader_build_failure (qui tronque lui-même son message). Un
        # `[:1500]` remis avant l'appel — sur l'argument ou sur la variable qui le porte —
        # cachait un noteur tué derrière ses avertissements. Seul le message « Échec de
        # compilation » du code soumis est encore tronqué dans le runner. Et toujours par
        # grader_build_failure, jamais harness_build_failure directement : elle reconnaît la
        # saturation du tmpfs du noteur (note_grader_build_saturation).
        for runner in (supervisor.run_java_rpc, supervisor.run_csharp_rpc,
                       supervisor.run_rust_rpc, supervisor.run_c_rpc, supervisor.run_go_rpc):
            with self.subTest(runner=runner.__name__):
                source = runner_source(runner)
                self.assertEqual(1, source.count("grader_build_failure("))
                self.assertNotIn("harness_build_failure(", source)
                # Messages du code soumis seulement : sa compilation (Java), sa compilation SEULE
                # (seul.err/seul.out) et celle, expirée, du serveur (STUDENT_BUILD_ERROR).
                student_lines = ('return None, "Échec de compilation :',
                                 "return None, STUDENT_BUILD_ERROR + ",
                                 '+ read_capped(os.path.join(case_dir, "seul.err"))',
                                 'or read_capped(os.path.join(case_dir, "seul.out"))')
                for line in source.splitlines():
                    if re.search(r"\[\s*:\s*\d+\s*\]", line):
                        self.assertTrue(
                            line.strip().startswith(student_lines),
                            "stderr tronqué hors du message de l'étudiant : " + line.strip())

    def test_killed_probe_worker_interrupts_instead_of_refusing(self):
        # cc1 tué sous la sonde : g++ sort en 1, que la sonde lisait « le nom ne compile pas ».
        def run(stderr):
            def fake(cmd, cwd, env, timeout_s, out_path, err_path, *rest, **kwargs):
                with open(err_path, "w", encoding="utf-8", newline="") as f:
                    f.write(stderr)
                return 1, False
            return fake
        with unittest.mock.patch.object(supervisor, "run_proc", run(self.GXX_KILLED)):
            with self.assertRaises(supervisor.ToolAborted):
                supervisor.c_reserved_names(["valeur"], "g++", "-std=c++20", self.directory, {})
        with unittest.mock.patch.object(supervisor, "run_proc",
                                        run("sonde.cpp:5:5: error: 'int valeur' redeclared\n")):
            self.assertEqual(["valeur"], supervisor.c_reserved_names(
                ["valeur"], "g++", "-std=c++20", self.directory, {}))

    def test_oom_kill_counter(self):
        path = os.path.join(self.directory, "memory.events")
        with open(path, "w", encoding="utf-8") as f:
            f.write("low 0\nhigh 0\nmax 28\noom 1\noom_kill 3\noom_group_kill 0\n")
        self.assertEqual(3, supervisor.oom_kills(path))
        self.assertIsNone(supervisor.oom_kills(os.path.join(self.directory, "absent")))
        self.assertTrue(supervisor.oom_killed_during(0, 1))
        self.assertFalse(supervisor.oom_killed_during(1, 1))
        self.assertFalse(supervisor.oom_killed_during(None, 1))
        self.assertFalse(supervisor.oom_killed_during(1, None))

    def test_reserved_name_probes_share_one_total_budget(self):
        # Les sondes (groupée, puis individuelles quand elle échoue) se partagent C_PROBE_BUDGET_S
        # AU TOTAL, le miroir de DockerEvaluator.toolsPerCaseMs : chacune reçoit le temps qui
        # RESTE. Horloge simulée : chaque sonde « dure » 3 s et échoue (nom refusé).
        now = [1000.0]
        timeouts = []
        def fake_run(cmd, cwd, env, timeout_s, out_path, err_path, *rest, **kwargs):
            timeouts.append(timeout_s)
            now[0] += 3
            return 1, False
        names = ["n%d" % k for k in range(supervisor.C_PROBE_MAX + 2)]
        with unittest.mock.patch.object(supervisor, "run_proc", fake_run), \
                unittest.mock.patch.object(supervisor.time, "monotonic", lambda: now[0]):
            with self.assertRaises(supervisor.ToolAborted):
                supervisor.c_reserved_names(names, "gcc", "-std=gnu17", self.directory, {})
        budget = supervisor.C_PROBE_BUDGET_S
        self.assertEqual([budget - 3 * k for k in range(len(timeouts))], timeouts)
        self.assertLessEqual(3 * len(timeouts), budget + 3)      # la dernière dépasse, puis arrêt
        self.assertLess(len(timeouts), supervisor.C_PROBE_MAX + 2)


    def test_auxiliary_tools_do_not_make_the_case_inconclusive(self):
        # `nm` ou le préprocesseur expirés/tués : run_proc posait expired/killed_by_signal sur
        # l'état DU CAS, qui devenait « non concluant » — un canari « fail » perdait sa force de
        # preuve (accusation à tort possible sous forte charge). run_aux_proc rend ces drapeaux
        # tels qu'avant l'appel ; la perte d'une sortie (disque saturé) reste comptée.
        saved = supervisor.EXIT_STATE
        try:
            supervisor.EXIT_STATE = supervisor.ExitState(0)
            def expired_and_lost(*args, **kwargs):
                supervisor.EXIT_STATE.expired = True
                supervisor.EXIT_STATE.killed_by_signal = True
                supervisor.EXIT_STATE.lost = True
                return None, True
            with unittest.mock.patch.object(supervisor, "run_proc", expired_and_lost):
                self.assertEqual((None, True), supervisor.run_aux_proc(["nm"], ".", {}, 1, "o", "e", None))
            state = supervisor.EXIT_STATE
            self.assertEqual((False, False, True), (state.expired, state.killed_by_signal, state.lost))
            # Un drapeau déjà posé par un autre processus du cas reste posé.
            state.expired = True
            with unittest.mock.patch.object(supervisor, "run_proc", lambda *a, **k: (0, False)):
                supervisor.run_aux_proc(["nm"], ".", {}, 1, "o", "e", None)
            self.assertTrue(state.expired)
        finally:
            supervisor.EXIT_STATE = saved
        # nm passe par run_aux_proc ; les compilations, javap, clang, le serveur RPC Java et les
        # sondes, non (leur expiration a déjà un sens pour le cas).
        c_rpc = runner_source(supervisor.run_c_rpc)
        self.assertIn('run_aux_proc(["nm", "--defined-only"', c_rpc)
        self.assertNotIn("run_aux_proc([\"python3\"", c_rpc)
        self.assertNotIn("run_aux_proc(", inspect.getsource(supervisor.c_reserved_names))
        self.assertNotIn("run_aux_proc(", inspect.getsource(supervisor.run_java_rpc))

    def test_grader_relays_harness_exception_or_panic(self):
        # Exception C++ ou panique Rust du HARNAIS (le code du prof) : sans relais préfixé
        # `[MOODIT] harnais: `, rpc_verdict présentait le stderr de l'étudiant comme la cause.
        cpp = supervisor.cpp_grader_source(cpp_model(), "return what() == 1;", "N")
        self.assertIn("#include <exception>", cpp)
        self.assertIn("moodit_protege(moodit_harnais)", cpp)
        # Bouchons C++ déclarés, jamais renommés par #define : une fonction soumise `what` ne
        # renomme pas e.what() du garde-fou.
        self.assertNotIn("#define what", cpp)
        self.assertNotIn("moodit_protege", supervisor.c_grader_source([], "return 1;", "N"))
        rust = supervisor.rust_grader_source([], "true", "N")
        self.assertLess(rust.index("::std::panic::set_hook("), rust.index("catch_unwind(moodit_harnais)"))
        # Compilation et exécution RÉELLES, avec le g++ et le rustc de la machine qui lance la
        # suite (le conteneur runner où on la monte, ou l'hôte de CI avant la construction des
        # images) ; partie IGNORÉE (skipTest, après les vérifications ci-dessus) sans eux.
        work = tempfile.mkdtemp()
        try:
            checks = []
            if shutil.which("g++"):
                body = ("struct E : std::exception {\n"
                        "    const char *what() const noexcept override { return \"boum\\nfaux\"; }\n"
                        "};\nthrow E();")
                checks.append(("g++", "noteur.cpp", supervisor.cpp_grader_source(cpp_model(), body, "NONCE42"),
                               ["g++", "-std=c++20", "-O1", "-fno-builtin", "noteur.cpp", "-o", "noteur", "-lm"],
                               "[MOODIT] harnais: boum faux"))
                checks.append(("g++ inconnu", "noteur.cpp", supervisor.cpp_grader_source(cpp_model(), "throw 42;", "NONCE42"),
                               ["g++", "-std=c++20", "-O1", "noteur.cpp", "-o", "noteur", "-lm"],
                               "[MOODIT] harnais: exception (type inconnu)"))
            if shutil.which("rustc"):
                checks.append(("rustc", "noteur.rs", supervisor.rust_grader_source([], "assert_eq!(1, 2);\ntrue", "NONCE42"),
                               ["rustc", "--edition", "2021", "noteur.rs", "-o", "noteur"],
                               "[MOODIT] harnais: assertion `left == right` failed"))
            if not checks:
                self.skipTest("ni g++ ni rustc sur cette machine : relais non exécutés")
            for label, name, source, build, expected in checks:
                with self.subTest(label=label):
                    with open(os.path.join(work, name), "w", encoding="utf-8") as f:
                        f.write(source)
                    built = subprocess.run(build, cwd=work, capture_output=True, text=True, timeout=300)
                    self.assertEqual(0, built.returncode, built.stderr[-800:])
                    ran = subprocess.run([os.path.join(work, "noteur")], cwd=work,
                                         capture_output=True, text=True, timeout=60)
                    self.assertNotEqual(0, ran.returncode)
                    relayed = [l for l in ran.stderr.splitlines() if l.startswith("[MOODIT] harnais: ")]
                    self.assertEqual(1, len(relayed), ran.stderr)
                    self.assertTrue(relayed[0].startswith(expected), relayed[0])
                    passed, detail = supervisor.rpc_verdict("NONCE42", ran.stderr, "bruit de l'étudiant")
                    self.assertFalse(passed)
                    self.assertTrue(detail.startswith("[MOODIT] harnais: "), detail)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def test_student_standard_includes_reach_the_grader(self):
        """`#include <utility>` du code soumis rendu au harnais dans le noteur ; commentaires,
        chaînes, chemins relatifs ou absolus ignorés."""
        src = ('#include <utility>\n#include "moi.h"\n// #include <vector>\n'
               '#include </etc/passwd>\n#include <../x>\n  #  include <bits/stdc++.h>\n'
               'const char *s = "#include <map>";\n#include <utility>\n')
        lines = [k + 1 for k in range(src.count("\n") + 1)]
        self.assertEqual("#include <utility>\n#include <bits/stdc++.h>\n",
                         supervisor.student_std_includes(src, lines))
        # Seulement les lignes que le préprocesseur a suivies (clang, include_lines).
        self.assertEqual("#include <bits/stdc++.h>\n", supervisor.student_std_includes(src, [6]))
        self.assertEqual("", supervisor.student_std_includes(src))
        self.assertIn('STUDENT_STD_INCLUDES = student_std_includes(\n        student_source, '
                      '[n for n in (inv.get("include_lines") or ()) if isinstance(n, int)])',
                      runner_source(supervisor.run_c_rpc))
        # La sonde des noms réservés ne voit que les en-têtes PROPRES au noteur.
        saved = supervisor.STUDENT_STD_INCLUDES
        try:
            supervisor.STUDENT_STD_INCLUDES = "#include <ctime>\n"
            self.assertNotIn("<ctime>", supervisor.c_probe_source(["time"], True))
            self.assertNotIn("ctime", supervisor.c_harness_headers(True))
            # Sonde `hidden` (noms que le harnais n'emploie pas, bouchons aussi au serveur) :
            # AVEC les en-têtes soumis — `struct clock` contre clock() de <ctime>.
            self.assertIn("<ctime>", supervisor.c_probe_source(["clock"], True, student=True))
            self.assertIn("deadline=probe_deadline, student=True)", runner_source(supervisor.run_c_rpc))
        finally:
            supervisor.STUDENT_STD_INCLUDES = saved
        # Macros de sélection de fonctionnalités reprises en tête du noteur (liste fermée).
        self.assertEqual("#define _GNU_SOURCE\n",
                         supervisor.student_feature_macros(
                             "#define _GNU_SOURCE\n# define _POSIX_C_SOURCE 200809L\n"
                             "#define N 5\n// #define _XOPEN_SOURCE 700\n#define _GNU_SOURCE\n"))
        saved = supervisor.STUDENT_STD_MACROS
        try:
            self.assertIn("cpp_class_clash_message(clash)", runner_source(supervisor.run_c_rpc))
            # Déplacement du bouchon : `noexcept` du code soumis s'il le déclare (std::vector
            # déplace à la réallocation seulement s'il l'est), sinon noexcept ; un déplacement
            # non noexcept ou inconnu fait contre-vérifier les réussites.
            self.assertTrue(supervisor.cpp_stub_move_nothrow({"nt": True}))
            self.assertFalse(supervisor.cpp_stub_move_nothrow({"nt": False}))
            self.assertTrue(supervisor.cpp_stub_move_nothrow({"nt": None}))
            model = types.SimpleNamespace(types={"a": {"nt": True}, "b": {"nt": False}})
            self.assertFalse(supervisor.cpp_move_inexact(model))
            model.types["c"] = {"nt": None}
            self.assertTrue(supervisor.cpp_move_inexact(model))
            self.assertIn("or cpp_move_inexact(model)", runner_source(supervisor.run_c_rpc))
            self.assertIn("clock", supervisor.cpp_class_clash_message({"clock"}))
            self.assertTrue(supervisor.needs_review(supervisor.cpp_class_clash_message({"clock"})))
            # Le programme direct garde _GNU_SOURCE (le noteur la reprend) ; les autres macros
            # du code soumis sont retirées après lui.
            direct = supervisor.direct_c_source("#define _GNU_SOURCE\n#define N 3\n", "return 1;")
            self.assertNotIn("#undef _GNU_SOURCE", direct)
            self.assertIn("#undef N", direct)
            supervisor.STUDENT_STD_MACROS = "#define _GNU_SOURCE\n"
            self.assertTrue(supervisor.c_grader_header(False).startswith("#define _GNU_SOURCE\n"))
            self.assertNotIn("_GNU_SOURCE", supervisor.c_probe_source(["f"], False))
        finally:
            supervisor.STUDENT_STD_INCLUDES = saved
        saved = supervisor.STUDENT_STD_INCLUDES
        try:
            supervisor.STUDENT_STD_INCLUDES = "#include <utility>\n"
            self.assertIn("#include <utility>", supervisor.c_grader_header(True))
        finally:
            supervisor.STUDENT_STD_MACROS = saved

    def test_grader_relay_of_submitted_text_is_bounded(self):
        # Le runtime du noteur relaie sur grader.err du texte venu du code soumis (panique Go,
        # exception Java, valeur citée par un assert_eq! Rust ou un Parse C#). Sans borne, 33 Mio
        # de texte poussaient grader.err au plafond FSIZE_LIMIT et le cas accusait le HARNAIS
        # (GRADER_ERR_CAPPED_DETAIL). Chaque relais est borné à GRADER_RELAY_CAP + marque.
        cap, mark = str(supervisor.GRADER_RELAY_CAP), supervisor.GRADER_RELAY_MARK
        self.assertEqual(4096, supervisor.GRADER_RELAY_CAP)
        self.assertLess(supervisor.GRADER_RELAY_CAP + 64, supervisor.FSIZE_LIMIT)
        java = supervisor.java_grader_source("return true;", "N")
        self.assertIn("if (texte.length() <= %s) { return texte; }" % cap, java)
        # Unités UTF-16, mais jamais entre un haut et un bas substitut (« ? » sinon).
        self.assertIn("int fin = java.lang.Character.isHighSurrogate(texte.charAt(%d)) ? %d : %s;"
                      % (supervisor.GRADER_RELAY_CAP - 1, supervisor.GRADER_RELAY_CAP - 1, cap), java)
        self.assertIn('return texte.substring(0, fin) + "%s";' % mark, java)
        self.assertIn('"appel refuse par le code soumis : " + borne(reponse)', java)
        self.assertIn('MooditRpc.ERREUR.println("[MOODIT] harnais: " + MooditRpc.borne(', java)
        with open(supervisor.GO_RT, encoding="utf-8") as f:
            go = f.read()
        self.assertIn("if len(brut) > %s {" % cap, go)
        # Coupe sur un début de caractère UTF-8 (jamais d'octet de continuation orphelin).
        self.assertIn("fin := %s" % cap, go)
        self.assertIn("for fin > 0 && brut[fin]&0xC0 == 0x80 {", go)
        self.assertIn('brut = brut[:fin] + "%s"' % mark, go)
        self.assertLess(go.index("brut := fmt.Sprint(r)"), go.index('"[MOODIT] harnais:"'))
        rust = supervisor.rust_grader_source([], "true", "N")
        self.assertIn("if moodit_msg.len() > %s {" % cap, rust)
        self.assertIn("let mut moodit_fin = %s;" % cap, rust)
        self.assertIn("while !moodit_msg.is_char_boundary(moodit_fin) {", rust)
        self.assertIn("moodit_fin -= 1;", rust)
        self.assertIn("moodit_msg.truncate(moodit_fin);", rust)
        self.assertIn('moodit_msg.push_str("%s");' % mark, rust)
        self.assertLess(rust.index("moodit_msg.truncate("), rust.index('"[MOODIT] harnais: {}"'))
        cpp = supervisor.cpp_grader_source(cpp_model(), "return 1;", "N")
        self.assertIn("while (moodit_fin <= %s && moodit_t[moodit_fin]) {" % cap, cpp)
        self.assertIn("moodit_fin = %s;" % cap, cpp)
        self.assertIn("while (moodit_fin > 0 && (((unsigned char) moodit_t[moodit_fin]) & 0xC0) == 0x80) {",
                      cpp)
        self.assertIn('fputs("%s", stderr);' % mark, cpp)
        cs = supervisor.cs_grader_source("return true;", "N")
        self.assertIn("if (moodit_msg.Length > %s) {" % cap, cs)
        self.assertIn("int moodit_fin = char.IsHighSurrogate(moodit_msg[%d]) ? %d : %s;"
                      % (supervisor.GRADER_RELAY_CAP - 1, supervisor.GRADER_RELAY_CAP - 1, cap), cs)
        self.assertIn('moodit_msg = moodit_msg.Substring(0, moodit_fin) + "%s";' % mark, cs)
        self.assertIn('"[MOODIT] harnais: "\n                + moodit_msg.Replace(', cs)
        # Exécution RÉELLE quand le compilateur est là (conteneur runner, hôte de CI) : un
        # message de plus de 4096 unités sort borné, marque comprise, sur UNE ligne
        # `[MOODIT] harnais:`, et la coupe ne laisse AUCUN caractère à moitié : « x » + « é »…
        # (2 octets) met la coupe à 4096 octets au milieu d'un « é » en Go et en C++ (Rust :
        # 3 octets par motif après un préfixe de 42 octets) ; « x » + « 😀 »… met la coupe à
        # 4096 unités UTF-16 entre un haut et un bas substitut en Java et en C#.
        work = tempfile.mkdtemp()
        try:
            checks = []
            if shutil.which("g++"):
                def cpp_fill(fill):
                    return supervisor.cpp_grader_source(
                        cpp_model(), "static char m[10002];\n" + fill +
                            "struct E : std::exception {\n"
                            "    const char *what() const noexcept override { return m; }\n"
                            "};\nthrow E();", "NONCE42")
                cpp_build = [["g++", "-std=c++20", "-O1", "noteur.cpp", "-o", "noteur", "-lm"]]
                checks.append(("g++ ascii", "noteur.cpp", cpp_fill(
                    "for (int i = 0; i < 10000; i++) { m[i] = 'x'; }\n"), cpp_build, ["noteur"], "octets"))
                checks.append(("g++ utf8", "noteur.cpp", cpp_fill(
                    "m[0] = 'x';\n"
                    "for (int i = 0; i < 5000; i++) {\n"
                    "    m[1 + 2 * i] = (char) 0xC3;\n"
                    "    m[2 + 2 * i] = (char) 0xA9;\n"
                    "}\n"), cpp_build, ["noteur"], "octets"))
            if shutil.which("rustc"):
                checks.append(("rustc utf8", "noteur.rs", supervisor.rust_grader_source(
                    [], 'assert_eq!("éx".repeat(4000), String::new());\ntrue', "NONCE42"),
                    [["rustc", "--edition", "2021", "noteur.rs", "-o", "noteur"]], ["noteur"], "octets"))
            if shutil.which("javac") and shutil.which("java"):
                # La fabrique des bouchons est générée avec eux (java_stub_file) : ici, vide.
                checks.append(("java hors BMP", "MooditGrader.java", supervisor.java_grader_source(
                    'if (true) { throw new RuntimeException("x" + "😀".repeat(3000)); }\nreturn true;',
                    "NONCE42") + supervisor.java_factory_source([]),
                    [["javac", "-encoding", "UTF-8", "-d", ".", "MooditGrader.java"]],
                    # Encodage de stderr FORCÉ : sous une locale non UTF-8 (console Windows,
                    # hôte de CI sans LANG) la JVM écrit « ? » pour tout caractère hors de sa
                    # page de code, substitut orphelin ou non. Le runner tourne en C.UTF-8.
                    ["java", "-Dstderr.encoding=UTF-8", "-Dsun.stderr.encoding=UTF-8",
                     "-cp", ".", "MooditGrader"], "utf16"))
            if shutil.which("mcs") and shutil.which("mono"):
                checks.append(("mcs hors BMP", "noteur.cs", supervisor.cs_grader_source(
                    'if (true) { throw new System.Exception("x" + string.Concat('
                    'System.Linq.Enumerable.Repeat("😀", 3000))); }\nreturn true;', "NONCE42"),
                    [["mcs", "-main:MooditGrader", "-out:noteur.exe", "noteur.cs"]],
                    ["mono", "noteur.exe"], "utf16"))
            if not checks:
                self.skipTest("ni g++, ni rustc, ni go, ni javac, ni mcs sur cette machine : "
                              "bornes non exécutées")
            env = dict(os.environ, LANG="C.UTF-8")
            prefix = "[MOODIT] harnais: "
            for label, name, source, builds, run, unit in checks:
                with self.subTest(label=label):
                    case = tempfile.mkdtemp(dir=work)
                    with open(os.path.join(case, name), "w", encoding="utf-8") as f:
                        f.write(source)
                    for build in builds:
                        built = subprocess.run(build, cwd=case, capture_output=True, text=True,
                                               env=env, timeout=300)
                        self.assertEqual(0, built.returncode, built.stderr[-800:])
                    if run == ["noteur"]:
                        run = [os.path.join(case, "noteur")]
                    ran = subprocess.run(run, cwd=case, capture_output=True, env=env,
                                         stdin=subprocess.DEVNULL, timeout=60)
                    raw = [l for l in ran.stderr.split(b"\n") if l.startswith(prefix.encode())]
                    self.assertEqual(1, len(raw), ran.stderr[:800])
                    # UTF-8 VALIDE : un octet de continuation orphelin (coupe en plein caractère)
                    # ferait échouer ce décodage strict.
                    # (« \r » final : println de la JVM sous Windows.)
                    line = raw[0].rstrip(b"\r").decode("utf-8")
                    self.assertTrue(line.endswith(mark), line[-80:])
                    # Ni U+FFFD (Go : octet orphelin passé par []rune ; C# : substitut orphelin)
                    # ni « ? » (Java : substitut orphelin) : aucun des messages n'en porte.
                    self.assertNotIn("�", line)
                    self.assertNotIn("?", line)
                    if unit == "octets":
                        size = len(line.encode("utf-8"))
                        floor = len(prefix) + supervisor.GRADER_RELAY_CAP - 4
                    else:
                        size = len(line.encode("utf-16-le")) // 2
                        floor = len(prefix) + supervisor.GRADER_RELAY_CAP - 2
                    self.assertLessEqual(size, len(prefix) + supervisor.GRADER_RELAY_CAP + len(mark))
                    self.assertGreater(size, floor)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def test_probe_sees_exactly_the_grader_headers(self):
        # Le noteur C++ inclut <exception> (relais des exceptions du harnais) : la sonde doit le
        # voir aussi, sinon `offsetof`, `ptrdiff_t`… échappaient au refus nommé et donnaient
        # « Le harnais ne compile pas ». Une seule fonction fournit les deux.
        def includes(source):
            return {l.strip() for l in source.splitlines() if l.strip().startswith("#include")}
        for cpp in (False, True):
            with self.subTest(cpp=cpp):
                header = supervisor.c_grader_header(cpp)
                self.assertTrue(supervisor.c_probe_source(["f"], cpp=cpp).startswith(header))
                grader = (supervisor.cpp_grader_source(cpp_model(), "return 1;", "N") if cpp
                          else supervisor.c_grader_source([], "return 1;", "N"))
                self.assertTrue(grader.startswith(header))
                # L'ENSEMBLE des #include, et pas seulement le préfixe : un en-tête ajouté
                # ailleurs dans le noteur (gabarit, CPP_GRADER_GUARD) échapperait à la sonde.
                self.assertEqual(
                    includes(grader),
                    includes(supervisor.c_probe_source(["f"], cpp=cpp)))
                # Et le message de refus nomme ces mêmes en-têtes.
                self.assertEqual(
                    sorted(l.split("<")[1].rstrip(">") for l in
                           includes(supervisor.c_probe_source(["f"], cpp=cpp))),
                    supervisor.c_harness_headers(cpp))
        self.assertIn("<exception>", supervisor.c_grader_header(True))
        self.assertNotIn("<exception>", supervisor.c_grader_header(False))
        self.assertIn('c_probe_source(subset, cpp=compiler != "gcc", classes=classes,\n'
                      '                                                student=student)',
                      inspect.getsource(supervisor.c_reserved_names))
        self.assertIn("exception", supervisor.c_harness_headers(True))
        self.assertNotIn("exception", supervisor.c_harness_headers(False))
        self.assertIn('c_harness_headers(ext == "cpp")', runner_source(supervisor.run_c_rpc))
        # Compilation réelle : cf. test_c_reserved_names_with_the_real_compilers (`offsetof`).

    def test_c_tools_have_short_dedicated_timeouts(self):
        # Mirroir de DockerEvaluator.toolsPerCaseMs (et de core) : 20 s de sondes, 10 s de `nm`
        # et deux lectures clang de 5 s par cas — et non 90 s chacun.
        self.assertEqual((20, 10, 5), (supervisor.C_PROBE_BUDGET_S, supervisor.NM_TIMEOUT_S,
                                       supervisor.LIST_TIMEOUT_S))
        source = runner_source(supervisor.run_c_rpc)
        self.assertEqual(2, source.count("LIST_TIMEOUT_S, "))
        nm_call = source[source.index('["nm", "--defined-only"'):]
        self.assertIn("NM_TIMEOUT_S", nm_call[:200])
        self.assertNotIn("COMPILE_TIMEOUT_S", nm_call[:200])


class DirectCrossCheckTest(unittest.TestCase):
    """#116 : contre-vérification DIRECTE. Un 0 n'est mis que si le chemin sans pont l'accorde ;
    son « vrai » ne fait jamais réussir un cas, il l'envoie à l'enseignant — sauf pour garder une
    réussite du noteur déjà acquise et contre-vérifiée (ExitState.verify_pass)."""

    def test_execute_case_cross_checks_real_cases_only(self):
        # Garde de execute_case : un canari ne passe JAMAIS par le chemin direct (falsifiable :
        # le harnais y tourne dans le processus étudiant) ; un cas réel, si.
        calls = []

        def fake_cross_check(language, case_dir, env, timeout_s, index, outcome, compile_error):
            calls.append(index)
            return outcome, compile_error

        def runner(case_dir, env, timeout_s, case_index):
            return supervisor.CaseOutcome(False, "Le harnais a renvoyé faux", ran=True), None

        with tempfile.TemporaryDirectory() as box, \
                unittest.mock.patch.object(supervisor, "BOX", box), \
                unittest.mock.patch.object(supervisor, "base_env",
                                           lambda case_dir: {"HOME": box, "TMPDIR": box}), \
                unittest.mock.patch.object(supervisor, "cross_check", fake_cross_check), \
                unittest.mock.patch.dict(supervisor.RUNNERS, {"essai": runner}):
            supervisor.execute_case("essai", {"index": 3, "canary": "fail"}, 5)
            supervisor.execute_case("essai", {"index": 4}, 5)
        self.assertEqual([4], calls)

    def test_nested_direct_class_reaches_private_members(self):
        # Méthode privée (défaut en C#) : la classe directe à part n'y a pas accès ; imbriquée
        # dans le type que le harnais nomme, elle y a accès. mcs veut `Hôte+Imbriqué`.
        src, entry = supervisor.direct_nested_source(
            "csharp", "using System;\nnamespace Geo {\n  public class Aide { }\n"
            "  public class Solution { static int Double(int x) { return x; } }\n}\n",
            "return Solution.Double(3) == 6;")
        self.assertEqual("Geo.Solution+MooditDirect", entry)
        self.assertLess(src.index("static int Double"), src.index("class MooditDirect"))
        self.assertLess(src.index("class MooditDirect"), src.rindex("}\n}"))
        src, entry = supervisor.direct_nested_source(
            "java", "public class Solution {\n    private static int r(int n) { return 0; }\n"
            "    static class Interne { }\n}\n", "return Solution.r(16) == 4;")
        self.assertEqual("Solution$MooditDirect", entry)
        self.assertIn("static final class MooditDirect", src)
        # Hôte = le type qui porte le membre privé que le harnais nomme, pas le premier nommé.
        _, entry = supervisor.direct_nested_source(
            "java", "class Aide { static int un() { return 1; } }\n"
            "public class Solution { private static int racine(int n) { return 0; } }\n",
            "return Aide.un() == 1 && Solution.racine(16) == 4;")
        self.assertEqual("Solution$MooditDirect", entry)
        # Aucun type du code soumis nommé par le harnais : pas de repli.
        self.assertIsNone(supervisor.direct_nested_source("java", "class A { }", "return true;"))

    def test_nested_direct_source_is_linear_in_declarations(self):
        # Revue #246 : chaque déclaration testée contre toutes les autres — 11 000 `class a{}`
        # (un code qui ne compile pas, au choix de l'étudiant) prenaient 21 s par cas réel.
        flat = "class a{}\n" * 11_000 + "class Solution { static int f() { return 1; } }\n"
        nested = "class a{" * 5_000 + "}" * 5_000 + "\nclass Solution { }\n"
        for src_text in (flat, nested):
            begin = time.perf_counter()
            _, entry = supervisor.direct_nested_source("java", src_text, "return Solution.f() == 1;")
            self.assertLess(time.perf_counter() - begin, 2.0)
            self.assertEqual("Solution$MooditDirect", entry)
        # Premier niveau seulement : une classe imbriquée du même nom n'est pas l'hôte.
        _, entry = supervisor.direct_nested_source(
            "java", "class Hote { static class Solution { } }\nclass Solution { }\n",
            "return Solution.class != null;")
        self.assertEqual("Solution$MooditDirect", entry)
        src, _ = supervisor.direct_nested_source(
            "java", "class Hote { static class Solution { } }\nclass Solution { }\n",
            "return Solution.class != null;")
        self.assertGreater(src.index("MooditDirect"), src.index("class Solution { }"))

    def test_header_colliding_helpers_are_renamed_around_the_submitted_code(self):
        # `int pow(int, int)` heurtait <math.h> du harnais : renommée le temps du code soumis,
        # puis rendue au harnais (#undef avant les en-têtes).
        src = supervisor.direct_c_source("int pow(int a, int b) { return a; }\n",
                                         "return pow(2.0, 2.0) == 4.0;", renames=("pow",))
        self.assertLess(src.index("#define pow __moodit_direct_pow"), src.index("int pow(int a"))
        self.assertLess(src.index("#undef pow"), src.index("#include <math.h>"))
        self.assertNotIn("__moodit_direct_", supervisor.direct_c_source("int f(void);", "return 1;"))
        # Verdict vidé, puis sortie sans les destructeurs ni les atexit du code soumis.
        tail = supervisor.direct_c_source("int f(void);", "return 1;")
        self.assertLess(tail.rindex("MOODIT_DIRECT:"), tail.rindex("fflush(stdout);"))
        self.assertLess(tail.rindex("fflush(stdout);"), tail.rindex("_Exit(0);"))


    def test_cut_direct_build_is_always_a_review(self):
        # Programme direct coupé par l'échéance : relecture, même quand le noteur a vu le code
        # soumis mourir (marqueur), et même pour un code qui ne compile pas seul.
        died = self.outcome(detail="[MOODIT] processus etudiant termine")
        (out, err), _ = self.run_cross(died, None, (supervisor.DIRECT_CUT, None))
        self.assertIsNone(out)
        self.assertEqual(supervisor.DIRECT_CUT_REVIEW, err)
        self.assertTrue(supervisor.needs_review(err))
        # Code qui ne compile pas seul : pas « compile avec le harnais » (rien n'a compilé).
        build = supervisor.STUDENT_BUILD_ERROR + " :\nerreur"
        (out, err), calls = self.run_cross(None, build, (supervisor.DIRECT_CUT, None))
        self.assertEqual([True], calls)
        self.assertIsNone(out)
        self.assertEqual(supervisor.DIRECT_CUT_REVIEW, err)

    def test_direct_compiles_share_one_deadline(self):
        # Les essais du chemin direct (direct, fonctions renommées, tous les noms) se partagent
        # DIRECT_COMPILES délais : chaque essai a au plus ce qui reste de l'échéance (80 s pris
        # deux fois : 20 s pour le troisième ; 90 s deux fois : plus rien, relecture).
        import tempfile
        # 1 s par essai : rien de coupé, « ne compile pas » (diagnostic). 80 s deux fois : 20 s
        # pour le troisième, qui échoue sans expirer, « ne compile pas ». 90 s deux fois : plus
        # rien pour le troisième, COUPÉ.
        for spent, expected, result in ((1, [90, 90, 90], supervisor.DIRECT_NOBUILD),
                                        (80, [90, 90, 20], supervisor.DIRECT_NOBUILD),
                                        (90, [90, 90], supervisor.DIRECT_CUT)):
            with self.subTest(spent=spent), tempfile.TemporaryDirectory() as case_dir:
                clock = [1000.0]
                timeouts = []

                def compile_student(*args, timeout_s, **kwargs):
                    timeouts.append(timeout_s)
                    clock[0] += spent
                    return 1, False

                def plan(language, area, *rest):
                    return {}, ["cc"], area, area, ["run"]

                with unittest.mock.patch.object(supervisor, "harness_rpc_body", lambda d: "return 1;"), \
                        unittest.mock.patch.object(supervisor, "submitted_source", lambda l, d: ("s.c", "int y1;")), \
                        unittest.mock.patch.object(supervisor, "direct_plan", plan), \
                        unittest.mock.patch.object(supervisor, "set_owner_mode_tree", lambda *a: None), \
                        unittest.mock.patch.object(supervisor, "student_build_env", lambda a: {}), \
                        unittest.mock.patch.object(supervisor, "read_capped", lambda p: "erreur"), \
                        unittest.mock.patch.object(supervisor, "compile_student", compile_student), \
                        unittest.mock.patch.object(supervisor, "direct_renames",
                                                   lambda *a: (("pow",), ("pow", "y1"))), \
                        unittest.mock.patch.object(supervisor.time, "monotonic", lambda: clock[0]):
                    verdict, _ = supervisor.direct_check("c", case_dir, {}, 5, 0)
                self.assertEqual(result, verdict)
                self.assertEqual(expected, timeouts)

    @staticmethod
    def inventory(functions=(), top=(), types=()):
        """Inventaire clang (cpp_api.py --api) réduit à ce que lit direct_renames."""
        return {"functions": [{"name": n, "ns": []} for n in functions],
                "top_names": list(top), "top_types": list(types)}

    def test_direct_renames_cover_declared_variables_and_types(self):
        with unittest.mock.patch.object(supervisor, "c_reserved_names",
                                        lambda names, *a: [n for n in names if n in ("y1", "pow")]):
            # (fonctions, tous) : la lecture large n'est essayée qu'après le repli d'avant.
            self.assertEqual((("pow",), ("pow", "y1")), supervisor.direct_renames(
                "c", self.inventory(["pow", "fval"], ["y1", "pow", "fval"]),
                "return fval(3) == 3;", "/x", {}))
            self.assertEqual(((), ("y1",)), supervisor.direct_renames(
                "c", self.inventory(["fval"], ["y1", "fval"]), "return fval(3) == 3;", "/x", {}))
            # Sans inventaire (code soumis qui ne compilait pas seul) : rien de renommé.
            self.assertEqual(((), ()), supervisor.direct_renames("c", None, "return 1;", "/x", {}))
        # Noms invalides ou d'un espace de noms écartés (l'inventaire est relu, jamais cru).
        with unittest.mock.patch.object(supervisor, "c_reserved_names", lambda names, *a: list(names)):
            got = supervisor.direct_renames("cpp", {
                "functions": [{"name": "ok", "ns": []}, {"name": "x;y", "ns": []},
                              {"name": "dedans", "ns": ["n"]}, "pasunobjet"],
                "top_names": ["ok", "a b", 3], "top_types": "pas une liste"}, "return 1;", "/x", {})
        self.assertEqual((("ok",), ("ok",)), got)

    def test_direct_renames_skip_names_the_harness_uses_and_other_languages(self):
        seen = []

        def probe(names, compiler, std, case_dir, env, classes=()):
            seen.append((tuple(names), compiler))
            return [n for n in names if n in ("pow", "abs")]

        with unittest.mock.patch.object(supervisor, "c_reserved_names", probe):
            got = supervisor.direct_renames(
                "c", self.inventory(["pow", "cube", "main"], ["pow", "cube", "main"]),
                "return cube(3) == 27;", "/x", {})
            self.assertEqual((("pow",), ("pow",)), got)
            # cube est nommée par le harnais, main n'est jamais renommée.
            self.assertEqual([(("pow",), "gcc")], seen)
            self.assertEqual(((), ()), supervisor.direct_renames("go", self.inventory(["pow"]),
                                                                 "return true", "/x", {}))
        # Une STRUCTURE soumise est sondée comme type (`struct timeval` des en-têtes), en C aussi.
        types = []
        with unittest.mock.patch.object(
                supervisor, "c_reserved_names",
                lambda names, compiler, std, case_dir, env, classes=(): types.append(set(classes)) or []):
            supervisor.direct_renames("c", self.inventory(["f"], ["timeval", "f"], ["timeval"]),
                                      "return f(3) == 3;", "/x", {})
        self.assertEqual([{"timeval"}], types)

        def aborted(*args):
            raise supervisor.ToolAborted("sonde expirée")

        with unittest.mock.patch.object(supervisor, "c_reserved_names", aborted):
            # Sonde interrompue : rien de renommé (au pire une relecture, jamais un 0).
            self.assertEqual(((), ()), supervisor.direct_renames(
                "cpp", self.inventory(["abs"], ["abs"]), "return true;", "/x", {}))

    @unittest.skipUnless(hasattr(os, "lchown") and os.name == "posix" and os.geteuid() == 0,
                         "root POSIX requis (droits posés par descripteur)")
    def test_student_dir_and_reset_never_follow_a_planted_link(self):
        import tempfile
        with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as outside:
            work = os.path.join(root, "work")
            os.mkdir(work)
            os.symlink(outside, os.path.join(work, "tmp"))
            before = os.stat(outside)
            tmp = supervisor.student_dir(work, "tmp")
            self.assertFalse(os.path.islink(tmp))
            self.assertEqual((before.st_uid, before.st_mode), (os.stat(outside).st_uid,
                                                              os.stat(outside).st_mode))
            os.symlink(outside, os.path.join(root, "etu_build"))
            os.chown(work, supervisor.STUDENT_UID, supervisor.STUDENT_GID)
            supervisor.reset_student_areas(root)
            self.assertEqual(["work"], os.listdir(root))
            self.assertEqual([], os.listdir(os.path.join(root, "work")))
            self.assertTrue(os.path.isdir(outside))

    def outcome(self, **kw):
        base = dict(passed=False, detail="Le harnais a renvoyé faux", ran=True)
        base.update(kw)
        return supervisor.CaseOutcome(**base)

    def run_cross(self, outcome, compile_error, verdict, language="go", state=None):
        calls = []

        def fake(language, case_dir, env, timeout_s, case_index, build_only=False,
                 allow_nested=True):
            calls.append(build_only if allow_nested else "sans_imbrique")
            return verdict

        saved = supervisor.EXIT_STATE
        supervisor.EXIT_STATE = state or supervisor.ExitState(0)
        try:
            with unittest.mock.patch.object(supervisor, "direct_check", fake):
                result = supervisor.cross_check(language, "/x", {}, 1, 0, outcome, compile_error)
        finally:
            supervisor.EXIT_STATE = saved
        return result, calls

    def test_go_main_is_renamed_indented_or_commented_but_not_in_strings(self):
        """`main` indenté ou suivi d'un commentaire : renommé (avant : « main redeclared », une
        réponse qui compile seule valait 0) ; une ligne `func main() {` dans une chaîne brute
        reste intacte ; une méthode `main` ou une fonction `mainX` aussi."""
        src = ("package main\nvar doc = `\nfunc main() {\n`\n  func main() /* entrée */ {\n}\n"
               "func mainX() {}\ntype T struct{}\nfunc (T) main() {}\n")
        out = supervisor.go_student_without_main(src)
        self.assertIn("var doc = `\nfunc main() {\n`", out)
        self.assertIn("  func __moodit_student_main() /* entrée */ {", out)
        self.assertIn("func mainX() {}", out)
        self.assertIn("func (T) main() {}", out)
        self.assertEqual("func __moodit_student_main() {\n}\n",
                         supervisor.go_student_without_main("func main() {\n}\n"))
        # `func` seul en fin de ligne, ou après une autre déclaration sur la même ligne.
        self.assertEqual("func\n__moodit_student_main() {}\n",
                         supervisor.go_student_without_main("func\nmain() {}\n"))
        self.assertEqual("var X = 1; func __moodit_student_main() {}\n",
                         supervisor.go_student_without_main("var X = 1; func main() {}\n"))
        self.assertEqual("x := afunc main()", supervisor.go_student_without_main("x := afunc main()"))

    def test_box_filled_during_the_run_is_space_not_review(self):
        """/box saturé par le code soumis pendant l'appel RPC : le chemin direct ne peut plus
        rien écrire — cause « espace », imputable (comme la garde d'avant-cas), et non une
        relecture que le code obtiendrait à volonté (toute réussite Go est contre-vérifiée)."""
        state = supervisor.ExitState(0)
        state.verify_pass = True
        with unittest.mock.patch.object(supervisor, "box_exhausted", return_value=True):
            for outcome in (self.outcome(passed=True, detail=""), self.outcome()):
                with self.subTest(passed=outcome.passed):
                    (out, err), calls = self.run_cross(outcome, None, (supervisor.DIRECT_PASS, None),
                                                       language="go", state=state)
                    self.assertIsNone(err)
                    self.assertEqual("espace", out.cause)
                    self.assertFalse(out.passed)
                    self.assertTrue(out.skipped)
                    self.assertEqual([], calls)

    def test_a_cross_checked_success_needs_the_direct_path(self):
        # verify_pass posé (harnais C# qui attrape une erreur, harness_catches) : la réussite du
        # noteur n'est gardée que si le chemin direct l'accorde.
        state = supervisor.ExitState(0)
        state.verify_pass = True
        passed = self.outcome(passed=True, detail="")
        (out, err), calls = self.run_cross(passed, None, (supervisor.DIRECT_FAIL, None),
                                           language="csharp", state=state)
        self.assertIsNone(out)
        self.assertEqual(supervisor.DIRECT_PASS_DISAGREES, err)
        self.assertTrue(supervisor.needs_review(err))
        self.assertEqual([False], calls)
        # Direct SANS verdict : message distinct, jamais celui d'une API absente.
        state = supervisor.ExitState(0)
        state.verify_pass = True
        (out, err), _ = self.run_cross(passed, None, (supervisor.DIRECT_UNFINISHED, None),
                                       language="csharp", state=state)
        self.assertIsNone(out)
        self.assertEqual(supervisor.DIRECT_PASS_UNCONFIRMED, err)
        self.assertTrue(supervisor.needs_review(err))
        # Direct qui ne COMPILE pas : le diagnostic suit, pour l'enseignant.
        state = supervisor.ExitState(0)
        state.verify_pass = True
        (out, err), _ = self.run_cross(passed, None, (supervisor.DIRECT_NOBUILD, "CS0122: inaccessible"),
                                       language="csharp", state=state)
        self.assertIsNone(out)
        self.assertTrue(err.startswith(supervisor.DIRECT_PASS_UNCONFIRMED))
        self.assertIn("CS0122: inaccessible", err)
        state = supervisor.ExitState(0)
        state.verify_pass = True
        (out, err), _ = self.run_cross(passed, None, (supervisor.DIRECT_PASS, None),
                                       language="csharp", state=state)
        self.assertIs(passed, out)
        # Sans verify_pass : une réussite n'est jamais contre-vérifiée.
        (out, _), calls = self.run_cross(passed, None, (supervisor.DIRECT_FAIL, None), language="csharp")
        self.assertIs(passed, out)
        self.assertEqual([], calls)

    def test_grader_saturation_in_direct_path_reaches_the_case_state(self):
        # Sonde de renommage du chemin direct sur un tmpfs du noteur saturé : grader_lost posé
        # sur l'état PROVISOIRE de direct_check doit atteindre celui du cas (panne rejouée).
        def saturated(case_dir):
            supervisor.EXIT_STATE.grader_lost = True
            raise supervisor.ToolAborted("saturé")

        saved = supervisor.EXIT_STATE
        self.addCleanup(setattr, supervisor, "EXIT_STATE", saved)
        supervisor.EXIT_STATE = state = supervisor.ExitState(0)
        with unittest.mock.patch.object(supervisor, "harness_rpc_body", saturated):
            with self.assertRaises(supervisor.ToolAborted):
                supervisor.direct_check("c", "/x", {}, 1, 0)
        self.assertIs(state, supervisor.EXIT_STATE)
        self.assertTrue(state.grader_lost)
        self.assertFalse(state.expired)

    def test_unwritable_direct_sources_go_to_review(self):
        # /box rempli par le code soumis pendant le RPC : l'écriture des sources directes lève
        # ENOSPC. Le chemin direct n'a rien dit — relecture, pas un 0 « environnement ».
        def full(*args, **kw):
            raise OSError(28, "No space left on device")

        # État NEUF : des drapeaux laissés par un test précédent (expired, lost…) faisaient sortir
        # cross_check avant le chemin direct.
        saved = supervisor.EXIT_STATE
        self.addCleanup(setattr, supervisor, "EXIT_STATE", saved)
        supervisor.EXIT_STATE = supervisor.ExitState(0)
        for compile_error in (None, supervisor.STUDENT_BUILD_ERROR + " : x"):
            with self.subTest(compile_error=compile_error), \
                    unittest.mock.patch.object(supervisor, "direct_check", full):
                out, err = supervisor.cross_check("go", "/x", {}, 1, 0, self.outcome(), compile_error)
                self.assertIsNone(out)
                self.assertEqual(supervisor.DIRECT_CUT_REVIEW, err)
                self.assertTrue(supervisor.needs_review(err))
        # Saturation du tmpfs du NOTEUR : panne de plateforme, l'exception remonte (rejouée).
        grader_full = OSError(28, "No space left on device",
                              os.path.join(supervisor.GRADER_PRIVATE, "c0", "sonde.c"))

        def grader(*args, **kw):
            raise grader_full

        with unittest.mock.patch.object(supervisor, "direct_check", grader):
            with self.assertRaises(OSError):
                supervisor.cross_check("c", "/x", {}, 1, 0, self.outcome(), None)
        self.assertEqual("interrompu", supervisor.exception_cause(grader_full))

    def test_unfinished_direct_run_never_confirms_the_zero(self):
        # Plantage, expiration ou lancement impossible en direct : aucun verdict, donc rien
        # n'accorde le 0 du chemin RPC — relecture.
        (out, err), calls = self.run_cross(self.outcome(), None, (supervisor.DIRECT_UNFINISHED, None))
        self.assertIsNone(out)
        self.assertEqual(supervisor.DIRECT_NO_VERDICT, err)
        self.assertTrue(supervisor.needs_review(err))
        # Le code soumis est mort AUSSI pendant l'appel RPC (message du noteur) : les deux chemins
        # l'accordent, le 0 de l'interruption reste.
        # Les DEUX marqueurs des noteurs, avec ou sans le préfixe du superviseur.
        for detail in ("[MOODIT] processus etudiant termine", "processus etudiant termine",
                       "[MOODIT] appel refuse par le code soumis", "appel refuse par le code soumis"):
            with self.subTest(detail=detail):
                died = self.outcome(detail=detail)
                (out, err), _ = self.run_cross(died, None, (supervisor.DIRECT_UNFINISHED, None))
                self.assertIs(died, out)
                self.assertIsNone(err)
        # Détail ordinaire (sans marqueur) : toujours sans verdict, relecture.
        (out, err), _ = self.run_cross(self.outcome(detail="Le harnais a renvoyé faux"), None,
                                       (supervisor.DIRECT_UNFINISHED, None))
        self.assertIsNone(out)
        self.assertEqual(supervisor.DIRECT_NO_VERDICT, err)

    def test_disagreement_sends_to_review_never_to_pass(self):
        (out, err), calls = self.run_cross(self.outcome(), None, (supervisor.DIRECT_PASS, None))
        self.assertIsNone(out)
        self.assertEqual(supervisor.DIRECT_DISAGREES, err)
        self.assertTrue(supervisor.needs_review(err))
        self.assertEqual([False], calls)

    def test_agreement_keeps_the_zero(self):
        original = self.outcome()
        (out, err), _ = self.run_cross(original, None, (supervisor.DIRECT_FAIL, None))
        self.assertIs(original, out)
        self.assertIsNone(err)

    def test_direct_build_failure_after_rpc_ran_goes_to_review_with_diagnostic(self):
        (out, err), _ = self.run_cross(self.outcome(), None, (supervisor.DIRECT_NOBUILD, "diag"))
        self.assertIsNone(out)
        self.assertTrue(err.startswith(supervisor.DIRECT_NO_BUILD))
        self.assertIn("diag", err)
        self.assertTrue(supervisor.needs_review(err))

    def test_student_build_error_kept_only_if_direct_build_fails_too(self):
        build = supervisor.STUDENT_BUILD_ERROR + " :\nerreur"
        (out, err), calls = self.run_cross(None, build, (supervisor.DIRECT_NOBUILD, "x"))
        self.assertEqual(build, err)
        self.assertEqual([True], calls)
        (out, err), _ = self.run_cross(None, build, (supervisor.DIRECT_FAIL, None))
        self.assertEqual(supervisor.DIRECT_BUILD_DISAGREES, err)
        self.assertTrue(supervisor.needs_review(err))

    def test_grader_build_error_is_review_when_the_harness_compiles_with_the_submission(self):
        # Noteur qui ne compile pas : le harnais compile-t-il avec le code soumis ? Oui → limite
        # des bouchons, relecture (jamais « ne compile pas », que la sonde de publication prend
        # pour une preuve) ; non → harnais cassé, le diagnostic reste.
        build = supervisor.HARNESS_BUILD_ERROR + " contre la signature du code soumis :\nG.java:2: x"
        (out, err), calls = self.run_cross(None, build, (supervisor.DIRECT_FAIL, None))
        self.assertIsNone(out)
        self.assertTrue(err.startswith(supervisor.GRADER_LIMIT_REVIEW), err)
        self.assertIn("G.java:2: x", err)
        self.assertFalse(supervisor.is_harness_build_failure(err))
        self.assertTrue(supervisor.needs_review(err))
        # Sans le repli imbriqué Java/C# : dans le type hôte, `carre(3)` non qualifié compilait.
        self.assertEqual(["sans_imbrique"], calls)
        for verdict in (supervisor.DIRECT_NOBUILD, supervisor.DIRECT_CUT):
            (out, err), _ = self.run_cross(None, build, (verdict, "diag"))
            self.assertEqual(build, err)
        self.assertEqual(supervisor.GRADER_LIMIT_REVIEW + ".",
                         supervisor.grader_limit_message(supervisor.HARNESS_BUILD_ERROR))
        # Repli imbriqué Java/C# permis sur ce chemin SEULEMENT si la classe séparée n'a buté que
        # sur des accès (membre privé relayé par réflexion) ; pas sur `carre(3)` non qualifié.
        access = supervisor.direct_access_errors_only
        self.assertTrue(access("java", "/b/MooditDirect.java:4: error: aide(int) has private "
                                       "access in Solution\n    return Solution.aide(2);\n1 error\n"))
        self.assertFalse(access("java", "/b/MooditDirect.java:4: error: aide(int) has private "
                                        "access in Solution\n/b/MooditDirect.java:5: error: "
                                        "cannot find symbol\n2 errors\n"))
        self.assertFalse(access("java", "/b/MooditDirect.java:4: error: cannot find symbol\n"))
        self.assertTrue(access("csharp", "a.cs(9,17): error CS0122: `Solution.Double(int)' is "
                                         "inaccessible due to its protection level\n"
                                         "a.cs(1,36): (Location of the symbol related to previous error)\n"))
        self.assertFalse(access("csharp", "a.cs(9,35): error CS0103: The name `Carre' does not exist\n"))
        self.assertFalse(access("java", "x" * 1500))
        self.assertFalse(access("cpp", "error: private"))
        self.assertFalse(access("java", ""))
        self.assertIn("if allow_nested or direct_access_errors_only(language, diag)",
                      inspect.getsource(supervisor.direct_check))

    def test_nothing_to_confirm_is_left_alone(self):
        # Réussi, sauté, interrompu, mort par signal, cause posée, review déjà décidée, langage
        # interprété : aucun appel au chemin direct.
        for out in (self.outcome(passed=True), self.outcome(skipped=True),
                    self.outcome(timed_out=True), self.outcome(killed=True),
                    self.outcome(cause="budget"), self.outcome(ran=False)):
            (res, err), calls = self.run_cross(out, None, (supervisor.DIRECT_PASS, None))
            self.assertIs(out, res)
            self.assertEqual([], calls)
        review = supervisor.api_mismatch_message("x")
        (res, err), calls = self.run_cross(None, review, (supervisor.DIRECT_PASS, None))
        self.assertEqual(review, err)
        self.assertEqual([], calls)
        (res, err), calls = self.run_cross(self.outcome(), None, (supervisor.DIRECT_PASS, None),
                                           language="python")
        self.assertEqual([], calls)

    def test_interrupted_case_is_not_cross_checked(self):
        for flag in ("expired", "killed_by_signal", "lost", "grader_lost"):
            state = supervisor.ExitState(0)
            setattr(state, flag, True)
            (res, err), calls = self.run_cross(self.outcome(), None,
                                               (supervisor.DIRECT_PASS, None), state=state)
            self.assertEqual([], calls, flag)

    def test_direct_verdict_reads_the_last_marked_line(self):
        v = supervisor.direct_verdict
        self.assertTrue(v("42", "bruit\nMOODIT_DIRECT:42:1\n"))
        self.assertFalse(v("42", "MOODIT_DIRECT:42:1\nMOODIT_DIRECT:42:0\n"))
        # Aucune ligne du bon jeton : le harnais n'a pas fini en direct — ni vrai ni faux.
        self.assertIsNone(v("42", "MOODIT_DIRECT:41:1\n"))
        self.assertIsNone(v("42", ""))
        self.assertIsNone(v("42", None))
        self.assertIs(False, v("42", "MOODIT_DIRECT:42:0\n"))

    def test_direct_sources_rename_main_and_carry_the_harness(self):
        c = supervisor.direct_c_source("int main(void){return 0;}", "return 1;", cpp=False)
        self.assertTrue(c.startswith("#define main __moodit_student_main\n"))
        self.assertLess(c.index("int main(void){return 0;}"), c.index("#undef main"))
        self.assertLess(c.index("#undef main"), c.index("#include <math.h>"))
        self.assertIn("{\nreturn 1;\n}", c)   # harnais mot pour mot (harness_verbatim)
        self.assertNotIn("catch", c)
        macros = supervisor.direct_c_source("#define return return 1 ||\n# define N 3\n"
                                            "/* #define CACHE 1 */\nint f(void){return N;}",
                                            "return f() == 3;")
        self.assertIn("#undef return\n#undef N\n#include", macros)
        self.assertNotIn("#undef CACHE", macros)
        cpp = supervisor.direct_c_source("", "return true;", cpp=True)
        self.assertIn("catch (...)", cpp)
        self.assertIn("#include <exception>", cpp)
        go = supervisor.direct_go_source("return true")
        # Enveloppe (panique rattrapée, jeton, marqueur) dans un paquet à part : le harnais est
        # une fermeture, le fichier du paquet soumis n'emploie aucun nom prédéclaré.
        self.assertIn('moodit_aide "moodit_direct/moodit_aide"', go)
        self.assertIn("moodit_aide.Lance(func() bool {", go)
        self.assertIn("recover()", supervisor.direct_go_helper())
        self.assertIn('"' + supervisor.DIRECT_MARK + '"', supervisor.direct_go_helper())
        # Paquets du harnais importés SEULEMENT s'il les emploie : une `var strings` soumise ne
        # doit pas entrer en conflit avec un import inutile ; la sortie passe sous alias.
        self.assertNotIn('"strings"', go)
        self.assertNotIn('\n    "fmt"', go)
        go = supervisor.direct_go_source('return strings.Contains("ab", "a") && math.Abs(-1) == 1')
        self.assertIn('\n    "strings"\n', go)
        self.assertIn('\n    "math"\n', go)
        self.assertNotIn('\n    "fmt"\n', go)
        for word in ("len(", "false", "recover", "nil"):
            self.assertNotIn(word, go)
        if shutil.which("go"):
            # Réel : `func len`, `func recover`, `var nil` soumises que le harnais ne nomme pas —
            # le programme direct compile et rend vrai (avant : « cannot use moodit_os.Args … as
            # string value in len », `recover() != nil` invalide), et une panique du harnais
            # donne faux.
            work = tempfile.mkdtemp()
            try:
                student = ("package main\n\nfunc len(s string) int { n := 0; for range s { n++ }; return n }\n"
                           "func recover() int { return 7 }\nvar nil = 3\n"
                           "func Longueur(s string) int { return len(s) }\nfunc main() {}\n")
                # `init` soumis qui détourne os.Stdout et os.Args : l'enveloppe les a figés avant
                # (avant : aucun marqueur, une relecture au lieu du 0).
                hijack = ("package main\n\nimport \"os\"\n\nfunc init() { os.Stdout = os.Stderr; "
                          "os.Args[1] = \"FAUX\"; os.Args = []string{\"x\", \"FAUX\"} }\n"
                          "func Longueur(s string) int { return 0 }\nfunc main() {}\n")
                for k, (student, harness, expected) in enumerate((
                        (student, 'return Longueur("ete") == 3', ":1"),
                        (student, 'var t []int\nreturn t[Longueur("ete")] == 0', ":0"),
                        (hijack, 'return Longueur("ete") == 3', ":0"))):
                    area = os.path.join(work, str(k))
                    files, cmd, cwd, artifact, run_cmd = supervisor.direct_plan(
                        "go", area, "Solution", student, harness, (), False)
                    os.makedirs(os.path.join(area, "moodit_aide"))
                    for fpath, text in files.items():
                        with open(fpath, "w", encoding="utf-8") as f:
                            f.write(text)
                    env = dict(os.environ, GOCACHE=os.path.join(work, "cache"))
                    build = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True,
                                           timeout=300)
                    self.assertEqual(0, build.returncode, build.stderr[-1500:])
                    run = subprocess.run(run_cmd + ["JETON"], capture_output=True, text=True,
                                         timeout=60)
                    self.assertIn(supervisor.DIRECT_MARK + "JETON" + expected, run.stdout)
            finally:
                shutil.rmtree(work, ignore_errors=True)
        rs = supervisor.direct_rust_source("fn main() {}\nfn f() -> i32 { 1 }", "f() == 1")
        self.assertIn("fn __moodit_student_main()", rs)
        self.assertIn("catch_unwind(moodit_harnais_direct)", rs)
        cs = supervisor.direct_cs_source("namespace N { class S {} }", "return true;", ["N"])
        self.assertIn("using N;", cs)
        self.assertIn("catch (global::System.Exception)", cs)
        java = supervisor.direct_java_source("return true;")
        self.assertIn("catch (java.lang.Throwable t)", java)
        self.assertNotIn("import ", java)

    def test_direct_plan_covers_every_rpc_language(self):
        self.assertEqual(set(supervisor.RUNNERS), set(supervisor.DIRECT_LANGUAGES))
        for language in supervisor.DIRECT_LANGUAGES:
            files, cmd, cwd, artifact, run_cmd = supervisor.direct_plan(
                language, "/a", "Solution.java", "code", "return true;")
            self.assertTrue(files, language)
            self.assertEqual("/a", cwd)
            self.assertTrue(all(path.startswith(os.path.join("/a", "")) for path in files), language)
        cmd = supervisor.direct_plan("cpp", "/a", None, "", "")[1]
        # Mêmes options que le serveur (c_rpc_attempt) : un 0 ne doit pas dépendre d'un drapeau.
        self.assertEqual(["g++", "-std=c++20", "-O1", "-fno-builtin"], cmd[:4])
        with self.assertRaises(ValueError):
            supervisor.direct_plan("python", "/a", None, "", "")


class ApiFromStartCodeTest(unittest.TestCase):
    """#116 : API lue dans le code de départ ; seul un harnais qui a TOURNÉ (ou un code soumis
    qui ne compile pas seul) donne un 0, toute autre issue va à l'enseignant."""

    def setUp(self):
        self.saved = supervisor.START_CODE

    def tearDown(self):
        supervisor.START_CODE = self.saved

    def test_needs_review_spares_only_student_build_and_platform(self):
        self.assertFalse(supervisor.needs_review("Échec de compilation :\nerreur"))
        self.assertFalse(supervisor.needs_review(supervisor.HARNESS_BUILD_ABORTED))
        self.assertTrue(supervisor.needs_review(supervisor.api_mismatch_message("x")))
        self.assertTrue(supervisor.needs_review(supervisor.HARNESS_BUILD_ERROR + " : y"))
        self.assertTrue(supervisor.needs_review("Aucune fonction exploitable dans l'API"))
        self.assertTrue(supervisor.needs_review(None))

    def test_api_mismatch_message_redacts_and_caps(self):
        token = "f" * 32
        supervisor.TOKENS[0] = token
        try:
            text = supervisor.api_mismatch_message(token + "z" * 5000)
        finally:
            supervisor.TOKENS.pop(0, None)
        self.assertTrue(text.startswith(supervisor.API_MISMATCH))
        self.assertNotIn(token, text)
        self.assertLess(len(text), 1800)

    def test_api_absent_member_reads_only_its_own_line(self):
        self.assertEqual("Double(int)", supervisor.api_absent_member(
            "bruit\n" + supervisor.API_ABSENT_LINE + "Double(int)\n"))
        self.assertIsNone(supervisor.api_absent_member("x [MOODIT] api absente : F"))
        self.assertIsNone(supervisor.api_absent_member(None))
        self.assertEqual(200, len(supervisor.api_absent_member(
            supervisor.API_ABSENT_LINE + "a" * 999)))
        self.assertTrue(supervisor.needs_review(supervisor.api_absent_message("F")))

    def attempts(self, results):
        calls = []

        def attempt(from_start):
            calls.append(from_start)
            value = results[from_start]
            if isinstance(value, Exception):
                raise value
            return value
        return attempt, calls

    def test_without_start_code_only_the_submission_api_is_used(self):
        supervisor.START_CODE = "  \n"
        attempt, calls = self.attempts({False: ("ok", None)})
        self.assertEqual(("ok", None), supervisor.run_with_api_sources(attempt))
        self.assertEqual([False], calls)

    def test_start_code_api_first_and_kept_when_it_grades(self):
        supervisor.START_CODE = "int f(int);"
        attempt, calls = self.attempts({True: ("graded", None)})
        self.assertEqual(("graded", None), supervisor.run_with_api_sources(attempt))
        self.assertEqual([True], calls)
        # Un vrai 0 de compilation seule (ou une interruption) n'est PAS rejoué.
        for message in ("Échec de compilation :\nx", supervisor.HARNESS_BUILD_ABORTED):
            attempt, calls = self.attempts({True: (None, message)})
            self.assertEqual((None, message), supervisor.run_with_api_sources(attempt))
            self.assertEqual([True], calls)

    def test_review_outcome_falls_back_to_the_submission_api(self):
        supervisor.START_CODE = "int f(int);"
        attempt, calls = self.attempts({True: (None, supervisor.api_mismatch_message("e")),
                                        False: ("graded", None)})
        self.assertEqual(("graded", None), supervisor.run_with_api_sources(attempt))
        self.assertEqual([True, False], calls)
        # Les deux à revoir : le message de l'énoncé, le plus parlant pour l'enseignant.
        first = (None, supervisor.api_mismatch_message("e"))
        attempt, _ = self.attempts({True: first,
                                    False: supervisor.SubmissionRefused("refus")})
        self.assertEqual(first, supervisor.run_with_api_sources(attempt))
        # Le repli qui rend un vrai 0 l'emporte.
        attempt, _ = self.attempts({True: first, False: (None, "Échec de compilation :\nx")})
        self.assertEqual((None, "Échec de compilation :\nx"),
                         supervisor.run_with_api_sources(attempt))

    def test_first_attempt_flags_do_not_leak_into_the_second(self):
        # Compilation du serveur de l'énoncé tuée (OOM) puis « API différente » : la seconde
        # tentative part d'un état propre, sinon son « faux » passait pour un cas tué.
        supervisor.START_CODE = "int f(int);"
        supervisor.EXIT_STATE = supervisor.ExitState()
        seen = []

        def attempt(from_start):
            if from_start:
                supervisor.EXIT_STATE.killed_by_signal = True
                supervisor.EXIT_STATE.expired = True
                return None, supervisor.api_mismatch_message("e")
            seen.append((supervisor.EXIT_STATE.expired, supervisor.EXIT_STATE.killed_by_signal))
            return "graded", None

        self.assertEqual(("graded", None), supervisor.run_with_api_sources(attempt))
        self.assertEqual([(False, False)], seen)
        self.assertFalse(supervisor.EXIT_STATE.killed_by_signal)
        # Les deux à revoir : la première sort, avec SES drapeaux.
        supervisor.EXIT_STATE = supervisor.ExitState()

        def both_review(from_start):
            if from_start:
                supervisor.EXIT_STATE.killed_by_signal = True
            return None, supervisor.api_mismatch_message("e")

        supervisor.run_with_api_sources(both_review)
        self.assertTrue(supervisor.EXIT_STATE.killed_by_signal)

    def test_refusal_is_a_review_outcome(self):
        supervisor.START_CODE = ""
        attempt, _ = self.attempts({False: supervisor.SubmissionRefused("nom réservé")})
        outcome = supervisor.run_with_api_sources(attempt)
        self.assertEqual((None, "nom réservé"), outcome)
        self.assertTrue(supervisor.needs_review(outcome[1]))

    def test_job_review_needs_a_review_case_and_coherent_canaries(self):
        review = supervisor.CaseOutcome(False, "x", skipped=True, cause="revoir")
        graded = supervisor.CaseOutcome(False, "faux", ran=True)
        self.assertTrue(supervisor.job_review("ok", [graded, review]))
        self.assertTrue(supervisor.job_review("indetermines", [review]))
        self.assertFalse(supervisor.job_review("incoherents", [review]))
        self.assertFalse(supervisor.job_review("ok", [graded]))

    def test_every_compiled_runner_compiles_the_submission_alone_first(self):
        # C# : seule tentative, API lue par réflexion sur l'assemblage compilé (comme javap).
        cs = inspect.getsource(supervisor.run_csharp_rpc)
        self.assertNotIn("run_with_api_sources(", cs)
        self.assertLess(cs.index('"-target:library"'), cs.index('"-main:MooditSrv.MooditServer"'))
        self.assertLess(cs.index('"-main:MooditSrv.MooditServer"'), cs.index('"--api"'))
        self.assertIn("api_mismatch_message(stderr_text)", cs)
        # C et C++ : seule tentative, API lue par clang (cpp_api.py) sur le code compilé seul.
        c = runner_source(supervisor.run_c_rpc)
        self.assertNotIn("run_with_api_sources(", c)
        self.assertLess(c.index("compile_student("), c.index('"--api"'))
        self.assertLess(c.index('"--api"'), c.index('"--discover"'))
        self.assertIn("api_mismatch_message(stderr_text)", c)
        # Go : seule tentative, API lue par go/types (go_api.go) sur le code compilé seul.
        go = runner_source(supervisor.run_go_rpc)
        self.assertNotIn("run_with_api_sources(", go)
        self.assertLess(go.index("compile_student("), go.index('"--api"'))
        self.assertLess(go.index('"--api"'), go.index('"--discover"'))
        self.assertIn("api_mismatch_message(stderr_text)", go)
        for runner in (supervisor.run_rust_rpc,):
            with self.subTest(runner=runner.__name__):
                source = inspect.getsource(runner)
                self.assertIn("seul.err", source)
                self.assertIn("run_with_api_sources(", source)
                self.assertLess(source.index("compile_student("),
                                source.index("run_with_api_sources("))
                self.assertIn("api_mismatch_message(stderr_text)", runner_source(runner))


# Rapport du dernier java_pair (java_api_model, `partial` : noms à surcharge non relayée).
JAVA_PAIR_REPORT = {}


def java_pair(student, harness, klass="Solution"):
    """Fait tourner pour de vrai (javac, javap, deux JVM reliées par des tubes croisés) le noteur
    et le serveur Java générés : « PASS » si le nonce sort, sinon « FAIL » ou l'étape en échec."""
    import threading
    work = tempfile.mkdtemp()
    try:
        dirs = {d: os.path.join(work, d) for d in ("es", "ec", "gs", "gc")}
        for d in dirs.values():
            os.makedirs(d)
        source = os.path.join(dirs["es"], klass + ".java")
        with open(source, "w", encoding="utf-8") as fh:
            fh.write(student)
        javac = ["javac", "-encoding", "UTF-8", "-nowarn"]
        done = subprocess.run(javac + ["-d", dirs["ec"], source], capture_output=True, text=True)
        if done.returncode:
            return "STUDENT_BUILD", done.stderr
        names = sorted(f[:-6] for f in os.listdir(dirs["ec"])
                       if f.endswith(".class") and supervisor.java_listed_class(f[:-6]))
        javap = subprocess.run(["javap", "-p", "-cp", dirs["ec"]] + names,
                               capture_output=True, text=True).stdout
        JAVA_PAIR_REPORT.clear()
        method_list, shapes, stubbed, main_statics = supervisor.java_api_model(
            javap, klass, harness, JAVA_PAIR_REPORT,
            frozenset(supervisor.JAVA_SEALED_DECL.findall(supervisor.blank_code(student))))
        files = {klass + ".java": supervisor.java_stub_file(
                     klass, method_list, shapes, {(i, tuple(t)) for _, i, t in main_statics}),
                 "MooditGrader.java": supervisor.java_grader_source(harness, "NONCE42")}
        for name, text in files.items():
            with open(os.path.join(dirs["gs"], name), "w", encoding="utf-8") as fh:
                fh.write(text)
        done = subprocess.run(javac + ["-d", dirs["gc"]] + [os.path.join(dirs["gs"], n) for n in files],
                              capture_output=True, text=True)
        if done.returncode:
            return "GRADER_BUILD", done.stderr + files[klass + ".java"]
        server = os.path.join(dirs["es"], "MooditServer.java")
        with open(server, "w", encoding="utf-8") as fh:
            fh.write(supervisor.java_server_source([klass] + [n for n in names if n != klass], stubbed))
        done = subprocess.run(javac + ["-cp", dirs["ec"], "-d", dirs["ec"], server],
                              capture_output=True, text=True)
        if done.returncode:
            return "SERVER_BUILD", done.stderr
        grader = subprocess.Popen(["java", "-cp", dirs["gc"], "MooditGrader"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        student_proc = subprocess.Popen(["java", "-cp", dirs["ec"], "MooditServer"],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL)

        def pump(src, dst):
            try:
                while True:
                    data = src.read1(4096)
                    if not data:
                        break
                    dst.write(data)
                    dst.flush()
            except (OSError, ValueError):
                pass
            try:
                dst.close()
            except OSError:
                pass

        for a, b in ((grader.stdout, student_proc.stdin), (student_proc.stdout, grader.stdin)):
            threading.Thread(target=pump, args=(a, b), daemon=True).start()
        try:
            grader.wait(timeout=60)
        finally:
            student_proc.kill()
            student_proc.wait()
        err = grader.stderr.read().decode("utf-8", "replace")
        grader.stderr.close()
        return ("PASS" if "NONCE42" in err else "FAIL"), err
    finally:
        shutil.rmtree(work, ignore_errors=True)


class JavaOopProxyTest(unittest.TestCase):
    """POO COMPLÈTE dans les bouchons Java (décision #116) : hiérarchie (`Forme f = new Carre(2)`),
    génériques (`Boite<Integer>`), méthodes `void`, objets passés et rendus par poignée, égalité,
    hachage et texte relayés. Avant, le bouchon était une classe finale isolée : le harnais
    polymorphe ou générique ne compilait pas (relecture), et `equals` comparait les poignées."""

    POLY = "\n".join([
        "interface Forme { double aire(); default String nom() { return \"forme\"; }",
        "  static int compte() { return 7; } }",
        "abstract class Base implements Forme, Comparable<Base> {",
        "  protected int c; Base(int c) { this.c = c; }",
        "  public abstract double aire();",
        "  public int compareTo(Base o) { return Double.compare(aire(), o.aire()); } }",
        "class Carre extends Base { Carre(int c) { super(c); } public double aire() { return c * c; }",
        "  public String nom() { return \"carre\"; } Carre copie() { return new Carre(c); }",
        "  public boolean equals(Object o) { return o instanceof Carre && ((Carre) o).c == c; }",
        "  public int hashCode() { return c; } }",
        "class Cercle extends Base { Cercle(int r) { super(r); } public double aire() { return 3 * c * c; } }",
        "public class Solution {",
        "  public static Forme fabrique(int c) { return c > 0 ? new Carre(c)",
        "      : new Forme() { public double aire() { return 1; } }; }",
        "  static Base plusGrand(Base a, Base b) { return a.compareTo(b) >= 0 ? a : b; } }", ""])
    GEN = "\n".join([
        "import java.util.*;",
        "class Boite<T extends Comparable<T>> { private List<T> l = new ArrayList<>();",
        "  void ajouter(T x) { l.add(x); } T get(int i) { return l.get(i); }",
        "  int taille() { return l.size(); }",
        "  static <V extends Comparable<V>> V plusGrand(V a, V b) { return a.compareTo(b) > 0 ? a : b; } }",
        "class IntBoite extends Boite<Integer> { void ajouter(Integer x) { super.ajouter(x * 10); } }",
        "record Point(int x, int y) { int somme() { return x + y; } }",
        "public class Solution { static Integer suivant(Integer x) { return x == null ? null : x + 1; } }",
        ""])

    def test_header_and_members_of_javap(self):
        header = supervisor.java_header(
            "abstract class Base<T extends java.lang.Comparable<T>> extends Racine<T> "
            "implements Forme, java.lang.Comparable<Base<T>> {")
        self.assertEqual(("class", True, "<T extends java.lang.Comparable<T>>", "Racine<T>"),
                         (header["kind"], header["abstract"], header["tparams"], header["extends"]))
        self.assertEqual(["Forme", "java.lang.Comparable<Base<T>>"], header["implements"])
        self.assertEqual({"T": "java.lang.Comparable<T>", "U": None, "V": "A"},
                         supervisor.java_type_vars("<T extends java.lang.Comparable<T>, U, V extends A & B>"))
        member = supervisor.java_member("  static <V extends java.lang.Comparable<V>> V max(V, V);")
        self.assertEqual(("<V extends java.lang.Comparable<V>>", "V", "max", ["V", "V"]),
                         (member["tparams"], member["ret"], member["name"], member["params"]))
        self.assertIsNone(supervisor.java_member("  Solution$Noeud<T> suivant;"))
        ctor = supervisor.java_member("  Solution$Noeud(T) throws java.lang.Exception;")
        self.assertEqual((None, "Solution$Noeud", ["T"]), (ctor["ret"], ctor["name"], ctor["params"]))

    def test_transportable_types_and_erasure(self):
        tvars = {"T": "java.lang.Comparable<T>"}
        kinds = {t: supervisor.java_transportable(t, tvars, {"Carre", "Boite"}, {"Carre", "Boite", "Cache"})
                 for t in ("int", "java.lang.String", "T", "java.lang.Integer", "java.lang.Object",
                           "Carre", "Boite<T>", "Boite<Cache>", "int[]", "java.util.List<T>", "Cache")}
        self.assertEqual({"int": "prim", "java.lang.String": "chaine", "T": "objet",
                          "java.lang.Integer": "objet", "java.lang.Object": "objet", "Carre": "objet",
                          "Boite<T>": "objet", "Boite<Cache>": None, "int[]": None,
                          "java.util.List<T>": None, "Cache": None}, kinds)
        self.assertEqual("void", supervisor.java_transportable("void", {}, set(), returning=True))
        self.assertIsNone(supervisor.java_transportable("void", {}, set()))
        self.assertEqual("java.lang.Comparable", supervisor.java_erasure("T", tvars))
        self.assertEqual("java.lang.Object", supervisor.java_erasure("U", {"U": None}))
        self.assertEqual("Boite", supervisor.java_erasure("Boite<T>", tvars))

    def test_bridges_are_dropped_but_real_overloads_stay(self):
        methods = [("int", "compareTo", ["Base"]), ("int", "compareTo", ["java.lang.Object"]),
                   ("Carre", "copie", []), ("Forme", "copie", []),
                   ("int", "f", ["Forme"]), ("int", "f", ["Carre"]),
                   ("void", "ajouter", ["java.lang.Integer"]), ("void", "ajouter", ["java.lang.Comparable"])]
        kept = supervisor.java_drop_bridges(methods, {"java.lang.Object", "java.lang.Comparable"})
        self.assertEqual([("int", "compareTo", ["Base"]), ("Carre", "copie", []),
                          ("int", "f", ["Forme"]), ("int", "f", ["Carre"]),
                          ("void", "ajouter", ["java.lang.Integer"])], kept)

    def test_a_class_without_parent_has_no_bridge(self):
        """`f(Integer)` puis `f(Object)` dans une classe SANS parent : deux vraies surcharges
        (javac ne ponte que la méthode d'un supertype). La seconde était écartée comme pont, et
        le harnais `f("x")` ne compilait pas."""
        javap = "\n".join([
            'Compiled from "S.java"', "public class Solution {", "  public Solution();",
            "  public java.lang.String f(java.lang.Integer);",
            "  public java.lang.String f(java.lang.Object);", "}",
            'Compiled from "S.java"', "class Base implements java.lang.Comparable<Base> {",
            "  Base();", "  public int compareTo(Base);", "  public int compareTo(java.lang.Object);",
            "}", ""])
        shapes = {t["name"]: t for t in supervisor.java_api_model(
            javap, "Solution", 'return new Solution().f("x") != null;')[1]}
        self.assertEqual([("java.lang.String", "f", ["java.lang.Integer"]),
                          ("java.lang.String", "f", ["java.lang.Object"])],
                         shapes["Solution"]["methods"])
        # Le pont de Base (qui a un parent) reste écarté.
        self.assertEqual([("int", "compareTo", ["Base"])], shapes["Base"]["methods"])

    def test_covariant_clone_bridge_is_dropped_without_parent(self):
        """`Point clone()` covariant dans une classe SANS parent : javac ajoute quand même le
        pont `Object clone()` (clone redéfinit Object::clone). Recopié, il donnait deux
        `clone()` au bouchon — « method clone() is already defined », noteur cassé."""
        javap = "\n".join([
            'Compiled from "S.java"', "class Point {", "  Point(int);", "  public int x();",
            "  public Point clone();",
            "  public java.lang.Object clone() throws java.lang.CloneNotSupportedException;",
            "}", ""])
        shapes = {t["name"]: t for t in supervisor.java_api_model(
            javap, "Point", "return new Point(1).clone().x() == 1;")[1]}
        self.assertEqual([("int", "x", []), ("Point", "clone", [])], shapes["Point"]["methods"])

    def test_erased_overload_survives_a_non_generic_parent(self):
        """`f(Integer)` et `f(Object)` : une vraie surcharge, gardée dans une classe qui
        implémente une interface NON générique, dans un record et dans une enum — seul un
        supertype paramétré (ou du code soumis) peut faire de `f(Object)` un pont."""
        for header in ("class P implements java.lang.Cloneable {",
                       "final class P extends java.lang.Record {",
                       "final class P extends java.lang.Enum<P> {"):
            with self.subTest(header=header):
                javap = "\n".join([
                    'Compiled from "S.java"', header, "  public int f(java.lang.Integer);",
                    "  public int f(java.lang.Object);", "}", ""])
                shapes = {t["name"]: t for t in supervisor.java_api_model(javap, "P", "")[1]}
                self.assertEqual(sorted(["java.lang.Integer", "java.lang.Object"]),
                                 sorted(m[2][0] for m in shapes["P"]["methods"] if m[1] == "f"))

    def test_erased_overload_is_judged_per_method(self):
        """Décision PAR méthode : sous une mère du code soumis non générique, ou à côté du
        `compareTo` de `Comparable<P>`, `f(Object)` reste une surcharge ; le vrai pont
        `compareTo(Object)` et celui d'une mère générique `A<T>` (`f(T)`) sont écartés."""
        def methods(javap, klass):
            shapes = {t["name"]: t for t in supervisor.java_api_model(javap, klass, "")[1]}
            return sorted((m[1], tuple(m[2])) for m in shapes[klass]["methods"])
        plain = "\n".join([
            'Compiled from "S.java"', "class A {", "  A();", "}",
            'Compiled from "S.java"', "class B extends A {", "  B();",
            "  public int f(java.lang.Integer);", "  public int f(java.lang.Object);", "}", ""])
        self.assertEqual([("f", ("java.lang.Integer",)), ("f", ("java.lang.Object",))],
                         methods(plain, "B"))
        comparable = "\n".join([
            'Compiled from "S.java"', "class P implements java.lang.Comparable<P> {", "  P();",
            "  public int compareTo(P);", "  public int f(java.lang.Integer);",
            "  public int f(java.lang.Object);", "  public int compareTo(java.lang.Object);", "}", ""])
        self.assertEqual([("compareTo", ("P",)), ("f", ("java.lang.Integer",)),
                          ("f", ("java.lang.Object",))], methods(comparable, "P"))
        generic = "\n".join([
            'Compiled from "S.java"', "class A<T> {", "  A();", "  public int f(T);", "}",
            'Compiled from "S.java"', "class B extends A<java.lang.Integer> {", "  B();",
            "  public int f(java.lang.Integer);", "  public int f(java.lang.Object);", "}", ""])
        self.assertEqual([("f", ("java.lang.Integer",))], methods(generic, "B"))

    def test_bridge_slots_private_unknown_jdk_and_far_ancestor(self):
        """Une méthode PRIVÉE de la mère générique n'est pas redéfinie (javac n'y met aucun
        pont) : `f(Object)` de la fille reste une surcharge. Un supertype générique inconnu du
        JDK donne la règle large (None) ; le pont d'un ancêtre LOINTAIN (grand-mère générique)
        est vu à travers une mère non générique."""
        def methods(javap, klass):
            shapes = {t["name"]: t for t in supervisor.java_api_model(javap, klass, "")[1]}
            return sorted((m[1], tuple(m[2])) for m in shapes[klass]["methods"])
        private = "\n".join([
            'Compiled from "S.java"', "class Base<T> {", "  Base();", "  private void f(T);", "}",
            'Compiled from "S.java"', "class D extends Base<java.lang.Integer> {", "  D();",
            "  public int f(java.lang.Integer);", "  public int f(java.lang.Object);", "}", ""])
        self.assertEqual([("f", ("java.lang.Integer",)), ("f", ("java.lang.Object",))],
                         methods(private, "D"))
        header = {"extends": "java.util.AbstractList<java.lang.Integer>", "implements": [],
                  "tparams": ""}
        self.assertIsNone(supervisor.java_bridge_slots("L", {"L": (header, "class L {")}, {}))
        far = "\n".join([
            'Compiled from "S.java"', "class G<T> {", "  G();", "  public int f(T);", "}",
            'Compiled from "S.java"', "class M extends G<java.lang.Integer> {", "  M();",
            "  public int f(java.lang.Integer);", "  public int f(java.lang.Object);", "}",
            'Compiled from "S.java"', "class F extends M {", "  F();",
            "  public int f(java.lang.Integer);", "  public int f(java.lang.Object);", "}", ""])
        self.assertEqual([("f", ("java.lang.Integer",))], methods(far, "F"))

    def test_bridge_slots_stay_linear_on_a_long_chain(self):
        """Longue chaîne d'héritage (250 classes de 96 méthodes) : chaque bloc lu une fois —
        le calcul par classe relisait tous les ancêtres (20 s dans l'image avant les bornes
        de la hiérarchie, à chaque cas)."""
        lines = []
        for i in range(250):
            ext = (" extends C%d" % (i - 1)) if i else ""
            lines += ['Compiled from "S.java"', "class C%d%s {" % (i, ext), "  C%d();" % i]
            lines += ["  public int m%d_%d(int);" % (i, k) for k in range(96)] + ["}"]
        javap = "\n".join(lines + [""])
        start = time.monotonic()
        try:
            supervisor.java_api_model(javap, "C249", "")
        except supervisor.SubmissionRefused:
            pass
        self.assertLess(time.monotonic() - start, 5.0)

    def test_stub_reproduces_the_hierarchy(self):
        javap = "\n".join([
            'Compiled from "S.java"', "interface Forme {", "  public abstract double aire();",
            "  public default java.lang.String nom();", "  public static int compte();", "}",
            'Compiled from "S.java"', "abstract class Base implements Forme, java.lang.Comparable<Base> {",
            "  protected int c;", "  Base(int);", "  public abstract double aire();",
            "  public int compareTo(Base);", "  public int compareTo(java.lang.Object);", "}",
            'Compiled from "S.java"', "class Carre extends Base {", "  Carre(int);",
            "  public double aire();", "  Carre copie();", "}", ""])
        method_list, shapes, stubbed, _ = supervisor.java_api_model(javap, "Carre", "")
        by = {s["name"]: s for s in shapes}
        self.assertEqual(["Forme", "java.lang.Comparable<Base>"], by["Base"]["implements"])
        self.assertEqual("Base", by["Carre"]["extends"])
        self.assertEqual([], by["Base"]["ctors"])               # abstraite : pas de `new Base(…)`
        self.assertEqual([("int", "compareTo", ["Base"])], [m for m in by["Base"]["methods"]
                                                             if m[1] == "compareTo"])
        self.assertEqual(sorted(["Forme", "Base", "Carre"]), sorted(stubbed))
        stub = supervisor.java_stub_file("Carre", method_list, shapes)
        self.assertIn("public class Carre extends Base {", stub.replace("final ", ""))
        self.assertIn("abstract class Base extends MooditObjet implements Forme, java.lang.Comparable<Base> {", stub)
        self.assertIn("interface Forme {", stub)
        self.assertIn("public static final class MooditImpl extends Base {", stub)
        self.assertIn("final class MooditImpl extends MooditObjet implements Forme {", stub)
        self.assertIn('super(new MooditRpc.Poignee(MooditRpc.nouvelle("Carre(int)"', stub)
        self.assertIn('return (Carre) MooditRpc.mobjet(__h, "copie()"', stub)
        self.assertIn('case "Base": return new Base.MooditImpl(p);', stub)
        self.assertIn('case "Carre": return new Carre(p);', stub)

    def test_stub_of_a_generic_class(self):
        javap = "\n".join([
            'Compiled from "S.java"', "class Boite<T extends java.lang.Comparable<T>> {",
            "  private java.util.List<T> l;", "  Boite();", "  void ajouter(T);", "  T get(int);",
            "  java.util.List<T> tout();",
            "  static <V extends java.lang.Comparable<V>> V plusGrand(V, V);", "}",
            'Compiled from "S.java"', "class IntBoite extends Boite<java.lang.Integer> {",
            "  IntBoite();", "  void ajouter(java.lang.Integer);",
            "  void ajouter(java.lang.Comparable);", "}", ""])
        method_list, shapes, _, _ = supervisor.java_api_model(javap, "Boite", "")
        by = {s["name"]: s for s in shapes}
        self.assertEqual("<T extends java.lang.Comparable<T>>", by["Boite"]["tparams"])
        self.assertEqual(["ajouter", "get"], [m[1] for m in by["Boite"]["methods"]])   # sans List
        self.assertEqual([("void", "ajouter", ["java.lang.Integer"])], by["IntBoite"]["methods"])
        self.assertEqual("Boite<java.lang.Integer>", by["IntBoite"]["extends"])
        stub = supervisor.java_stub_file("Boite", method_list, shapes)
        self.assertIn("public final class Boite<T extends java.lang.Comparable<T>> extends MooditObjet {",
                      stub.replace("public class", "public final class"))
        self.assertIn('MooditRpc.mvoid(__h, "ajouter(java.lang.Comparable)", '
                      'new java.lang.Object[]{MooditRpc.dyn(a0)});', stub)
        self.assertIn('return (T) MooditRpc.mobjet(__h, "get(int)"', stub)
        self.assertIn("public static <V extends java.lang.Comparable<V>> V plusGrand(V a0, V a1) {", stub)
        # Nom EFFACÉ sur le fil : la réflexion du serveur compare les types effacés.
        self.assertIn('"plusGrand(java.lang.Comparable,java.lang.Comparable)"', stub)

    def test_wire_values_are_tagged_on_both_sides(self):
        grader = supervisor.java_grader_source("return true;", "N")
        server = supervisor.java_server_source(["Solution"], ["Solution", "Carre"])
        for tag in ("I", "J", "D", "O"):
            self.assertIn("case '%s':" % tag, grader)
            self.assertIn("case '%s':" % tag, server)
        self.assertIn('new java.lang.String[] {"Solution", "Carre"}', server)
        self.assertIn("encode(m.invoke(instance, convertis), m.getReturnType())", server)
        # Même objet, même poignée (`==`), et RPC sérialisés (un fil à la fois sur le tube).
        self.assertIn("POIGNEES.get(objet)", server)
        self.assertIn("private static synchronized java.lang.String attend(", grader)

    def _pair(self, student, harness, klass="Solution"):
        if not (shutil.which("javac") and shutil.which("java") and shutil.which("javap")):
            self.skipTest("javac, javap ou java absents : aller-retour non exécuté")
        return java_pair(student, harness, klass)

    def test_polymorphism_round_trip(self):
        for harness in (
                "Forme f = new Carre(2); Base b = new Cercle(1);"
                " return f.aire() == 4 && b.aire() == 3 && f.nom().equals(\"carre\") && b.nom().equals(\"forme\");",
                "Forme f = Solution.fabrique(3); Forme g = Solution.fabrique(0);"
                " return f instanceof Carre && f.aire() == 9 && !(g instanceof Carre) && g.aire() == 1;",
                "Carre a = new Carre(2); return Solution.plusGrand(a, new Cercle(0)) == a && Forme.compte() == 7;",
                "Carre a = new Carre(2), b = new Carre(2); java.util.Set<Carre> s = new java.util.HashSet<>();"
                " s.add(a); s.add(b); return a.equals(b) && a != b && s.size() == 1 && a.copie().equals(a);",
                "java.util.List<Base> l = new java.util.ArrayList<>(java.util.List.of(new Carre(3), new Cercle(1)));"
                " java.util.Collections.sort(l); return l.get(0).aire() == 3;"):
            with self.subTest(harness=harness):
                verdict, err = self._pair(self.POLY, harness)
                self.assertEqual("PASS", verdict, err)
        verdict, _ = self._pair(self.POLY, "return new Carre(2).aire() == 5;")
        self.assertEqual("FAIL", verdict)

    def test_generics_round_trip(self):
        for harness in (
                "Boite<Integer> b = new Boite<>(); b.ajouter(3); b.ajouter(9);"
                " return b.taille() == 2 && b.get(1) == 9;",
                "Boite<String> b = new Boite<>(); b.ajouter(\"zèbre\"); return b.get(0).equals(\"zèbre\");",
                "return Boite.plusGrand(3, 8) == 8 && Boite.plusGrand(\"a\", \"b\").equals(\"b\");",
                "IntBoite b = new IntBoite(); b.ajouter(2); Boite<Integer> p = b; p.ajouter(1);"
                " return b.get(0) == 20 && b.get(1) == 10;",
                "return new Point(1, 2).equals(new Point(1, 2)) && !new Point(1, 2).equals(new Point(2, 1))"
                " && new Point(1, 2).somme() == 3 && Solution.suivant(4) == 5 && Solution.suivant(null) == null;"):
            with self.subTest(harness=harness):
                verdict, err = self._pair(self.GEN, harness)
                self.assertEqual("PASS", verdict, err)

    def test_private_generic_parent_method_does_not_clash_with_child_overloads(self):
        """`private int g(T)` de `Base<T>` sous `E extends Base<Integer>` qui déclare `g(Integer)`
        et `g(Object)` : la méthode privée n'est pas relayée par le bouchon de la mère (même
        effacement que `g(Object)` : « name clash », le noteur ne compilait plus)."""
        student = ("public class Solution { public static void main(String[] a) {} }\n"
                   "class Base<T> { private int g(T t) { return 0; } public int h(T t) { return 0; } }\n"
                   "class E extends Base<Integer> { public int g(Integer x) { return 1; }"
                   " public int g(Object o) { return 2; } }\n")
        verdict, err = self._pair(student, "E e = new E(); return e.g(1) == 1 && e.g(\"x\") == 2"
                                           " && e.h(3) == 0;")
        self.assertEqual("PASS", verdict, err)
        verdict, _ = self._pair(student, "return new E().g(\"x\") == 1;")
        self.assertEqual("FAIL", verdict)

    def test_private_parent_members_are_blocked_by_erased_signature(self):
        """Critère de javac, la signature EFFACÉE : variable de type dans un type générique
        (`g(Boite<T>)` contre `g(Boite<String>)`), du côté de la fille (classe `E<T>` ou méthode
        `<U> g(U)` contre `private g(Object)`), même clé après substitution avec un autre retour
        — le membre privé de la mère est retiré, le noteur compile ; `private g(T)` contre
        `g(String)` ne heurte rien et reste appelable."""
        boite = "class Boite<X> { }\n"
        cases = [
            ("class Base<T> { private int g(Boite<T> b) { return 0; } }\n"
             "class E extends Base<Integer> { public int g(Boite<String> b) { return 1; } }\n",
             "return new E().g(new Boite<String>()) == 1;"),
            ("class Base { private int g(Object o) { return 0; } }\n"
             "class E<T> extends Base { public int g(T t) { return 1; } }\n",
             "return new E<String>().g(\"x\") == 1;"),
            ("class Base { private int g(Object o) { return 0; } }\n"
             "class E extends Base { public <U> int g(U t) { return 1; } }\n",
             "return new E().g(\"x\") == 1;"),
            ("class Base<T> { private int g(Boite<T> b) { return 0; } }\n"
             "class E extends Base<Integer> { public String g(Boite<Integer> b) { return \"a\"; } }\n",
             "return new E().g(new Boite<Integer>()).equals(\"a\");"),
            ("class Base<T> { private int g(T t) { return 5; } }\n"
             "class E extends Base<Integer> { public int g(String s) { return 1; } }\n",
             "return new Base<Integer>().g(3) == 5 && new E().g(\"s\") == 1;"),
        ]
        for body, harness in cases:
            with self.subTest(body=body[:60]):
                student = ("public class Solution { public static void main(String[] a) {} }\n"
                           + boite + body)
                verdict, err = self._pair(student, harness)
                self.assertEqual("PASS", verdict, err)

    def test_flattened_statics_and_inherited_interface_members_by_erasure(self):
        """Statiques aplaties dans la principale dédoublonnées par signature EFFACÉE
        (`A.k(Object)` contre `B.<U>k(U)`, `k(Boite<String>)` contre `k(Boite<Integer>)`,
        instance `Solution.k(Object)` contre `B.<U>k(U)`) ; membre privé d'une mère retiré s'il
        heurte ce qu'un descendant HÉRITE d'une interface (`default int h()`)."""
        cases = [
            ("class A { static int k(Object o) { return 1; } }\n"
             "class B { static <U> int k(U u) { return 2; } }\n", "return Solution.f(3) == 3;"),
            ("class Boite<X> { }\nclass A { static int k(Boite<String> b) { return 1; } }\n"
             "class B { static int k(Boite<Integer> b) { return 2; } }\n", "return Solution.f(3) == 3;"),
            ("class B { static <U> int k(U u) { return 2; } }\n", "return Solution.f(3) == 3;"),
            ("interface I { default int h() { return 1; } }\n"
             "class Base { private String h() { return \"b\"; } int k() { return 2; } }\n"
             "class D extends Base implements I { }\n",
             "return new Base().k() == 2 && new D().h() == 1;"),
        ]
        for k, (body, harness) in enumerate(cases):
            with self.subTest(case=k):
                inst = "    int k(Object o) { return 0; }\n" if k == 2 else ""
                verdict, err = self._pair(
                    "public class Solution {\n    static int f(int x) { return x; }\n" + inst
                    + "    public static void main(String[] a) {}\n}\n" + body, harness)
                self.assertEqual("PASS", verdict, err)
        # La BONNE méthode est appelée : une statique plus précise d'une autre classe
        # (`A.k(String)`) n'est pas aplatie dans la principale — sans quoi un `Solution.k`
        # faux réussissait par `A.k` ; élargissement (`Aide.k(int)` contre `Solution.k(long)`).
        # Effacement DÉCLARÉ de l'ancêtre (`Base<T>.k(T)` contre `A.k(Object)`) et pont de
        # visibilité (`public class Solution extends Base<Integer>`, Base non publique).
        exact = [
            ("public class Solution { static int k(Object o) { return %s; }\n"
             "    public static void main(String[] a) {} }\nclass A { static int k(String s) { return 3; } }\n",
             "return Solution.k(\"b\") == 3 && A.k(\"b\") == 3;"),
            ("public class Solution { int k(Object o) { return %s; }\n"
             "    public static void main(String[] a) {} }\nclass A { static int k(String s) { return 3; } }\n",
             "return new Solution().k(\"b\") == 3;"),
            ("public class Solution { static long k(long x) { return %s; }\n"
             "    public static void main(String[] a) {} }\nclass Aide { static int k(int x) { return 3; } }\n",
             "return Solution.k(3) == 3;"),
            ("public class Solution extends Base<Integer> { int f() { return %s; }\n"
             "    public static void main(String[] a) {} }\nclass Base<T> { public int k(T t) { return 1; } }\n"
             "class A { static int k(Object o) { return 2; } }\n",
             "return new Solution().f() == 3 && new Solution().k(5) == 1 && A.k(\"x\") == 2;"),
        ]
        for k, (template, harness) in enumerate(exact):
            for value, expected in (("3", "PASS"), ("0", "FAIL")):
                with self.subTest(exact=k, value=value):
                    verdict, err = self._pair(template % value, harness)
                    self.assertEqual(expected, verdict, err)

    def test_static_fields_and_enum_constants_are_relayed(self):
        """Constantes d'énumération et champs `static final` relayés (lus au serveur) ; champ
        d'instance, statique modifiable, constante en étiquette de `switch` : relecture."""
        student = ("public class Solution { public static final int MAX = %s;\n"
                   "    public static final String NOM = \"abc\";\n"
                   "    static Couleur suivante(Couleur c) { return c == Couleur.ROUGE ? Couleur.VERT : Couleur.ROUGE; }\n"
                   "    public static void main(String[] a) {} }\n"
                   "enum Couleur { ROUGE, VERT }\n")
        # Valeur RENDUE d'abord, constante ensuite : même bouchon (identité) ; champ non nommé
        # non encodable (`Object VERROU`) : pas relayé, la classe reste utilisable.
        harness = ("return Solution.suivante(Couleur.VERT) == Couleur.ROUGE && Solution.MAX == 10\n"
                   "    && Solution.NOM.equals(\"abc\") && Solution.suivante(Couleur.ROUGE) == Couleur.VERT;")
        student = student.replace("public static void main", "static final Object VERROU = new Object();\n"
                                  "    public static void main")
        for value, expected in (("10", "PASS"), ("11", "FAIL")):
            with self.subTest(value=value):
                verdict, err = self._pair(student % value, harness)
                self.assertEqual(expected, verdict, err)
        # Interface SPÉCIALISÉE (`IntOp extends Op<Integer>`) rendue par une lambda : le relais
        # `ap(java.lang.Integer)` trouve `ap(java.lang.Object)`.
        verdict, err = self._pair(
            "public class Solution { static IntOp succ() { return x -> x + 1; }\n"
            "    public static void main(String[] a) {} }\n"
            "interface Op<T> { T ap(T x); }\ninterface IntOp extends Op<Integer> {}\n",
            "return Solution.succ().ap(3) == 4;")
        self.assertEqual("PASS", verdict, err)
        # Forme non reproduite (méthode héritée d'Enum) : le NOTEUR ne compile pas — classée par
        # cross_check (harnais compilé avec le code soumis), plus par motif dans run_java_rpc.
        verdict, _ = self._pair("public class Solution { public static void main(String[] a) {} }\n"
                                "enum Couleur { ROUGE, VERT }\n", "return Couleur.ROUGE.ordinal() == 0;")
        self.assertEqual("GRADER_BUILD", verdict)
        self.assertNotIn("java_harness_fields", runner_source(supervisor.run_java_rpc))
        self.assertEqual({"mods": {"public", "static", "final"}, "type": "Solution$Couleur", "name": "ROUGE"},
                         supervisor.java_field("  public static final Solution$Couleur ROUGE;"))
        self.assertIsNone(supervisor.java_field("  public int f(int);"))
        self.assertIsNone(supervisor.java_field("  private static final Couleur[] $VALUES;"))

    def test_sealed_hierarchies_and_redirected_streams(self):
        """`sealed … permits` reproduit (un `switch` exhaustif sans `default` compile au noteur) ;
        `System.setOut` du harnais avant son premier appel ne détourne plus les requêtes."""
        student = ("public class Solution { public static void main(String[] a) {} }\n"
                   "sealed interface Forme permits Carre, Rond { int cotes(); }\n"
                   "final class Carre implements Forme { public int cotes() { return %s; } }\n"
                   "non-sealed class Rond implements Forme { public int cotes() { return 0; } }\n"
                   "abstract sealed class Animal permits Chat {}\nfinal class Chat extends Animal {}\n")
        harness = ("Forme f = new Carre();\nint n = switch (f) { case Carre c -> c.cotes(); "
                   "case Rond r -> -1; };\nreturn n == 4;")
        version = (subprocess.run(["javac", "-version"], capture_output=True, text=True)
                   if shutil.which("javac") else None)
        major = version and re.search(r"javac (\d+)", version.stdout + version.stderr)
        # Motifs dans un `switch` : Java 21 (l'image java en a 25).
        cases = (("4", "PASS"), ("3", "FAIL")) if major and int(major.group(1)) >= 21 else ()
        for value, expected in cases:
            with self.subTest(value=value):
                verdict, err = self._pair(student % value, harness)
                self.assertEqual(expected, verdict, err)
        # Classe abstraite permise sans sous-classe (`non-sealed`) ; sous-classe anonyme, dans le
        # harnais, d'une classe sans sous-classe soumise (bouchon non `final`).
        verdict, err = self._pair(
            "public class Solution { public static void main(String[] a) {} }\n"
            "sealed interface Forme permits Base {}\n"
            "abstract non-sealed class Base implements Forme { public int k() { return 2; } }\n"
            "class Source { private final int v; Source(int v) { this.v = v; }\n"
            "    public int valeur() { return v; } }\n",
            "Source s = new Source(5) { public int valeur() { return 7; } };\n"
            "return s.valeur() == 7;")
        self.assertEqual("PASS", verdict, err)
        verdict, err = self._pair(
            "public class Solution { static int k() { System.out.print(\"x\"); return 3; }\n"
            "    public static void main(String[] a) {} }\n",
            "java.io.ByteArrayOutputStream b = new java.io.ByteArrayOutputStream();\n"
            "System.setOut(new java.io.PrintStream(b));\nreturn Solution.k() == 3;")
        self.assertEqual("PASS", verdict, err)
        # Méthode privée d'instance d'une interface : les classes et records qui l'implémentent
        # compilent au noteur.
        verdict, err = self._pair(
            "public class Solution { public static void main(String[] a) {} }\n"
            "interface Salut { default String salue(String n) { return deco(n); }\n"
            "    private String deco(String n) { return \"<\" + n + \">\"; } }\n"
            "class S implements Salut {}\nrecord R(int v) implements Salut {}\n",
            "return new S().salue(\"x\").equals(\"<x>\") && new R(1).salue(\"y\").equals(\"<y>\");")
        self.assertEqual("PASS", verdict, err)
        # Sous-classe anonyme d'un bouchon, motif de type : contre-vérifiés ; imbriquée privée lue.
        for harness in ("Source s = new Source(5) { public int valeur() { return 1; } };",
                        "return switch (f) { case Marque m -> false; default -> true; };",
                        "return switch (o) { case Marque m when o != null -> false; default -> true; };",
                        "return switch (o) { case final Marque M -> false; default -> true; };"):
            self.assertTrue(supervisor.JAVA_SEMANTIC_PATTERNS.search(supervisor.blank_code(harness)))
        self.assertFalse(supervisor.JAVA_SEMANTIC_PATTERNS.search("return new Carre(2).aire() == 4;"))
        self.assertEqual(["Noeud"], supervisor.JAVA_PRIVATE_NESTED.findall(
            "public class Solution { private static class Noeud {} static class Autre {} }"))
        self.assertEqual(["Forme"], supervisor.JAVA_SEALED_DECL.findall(
            "sealed interface Forme permits A {} non-sealed class A implements Forme {}"))

    def test_unrelayed_overloads_are_reported_and_interface_implementations_kept(self):
        """Surcharge NON relayée (`k(char)`, `k(float)`, `k(Number)`, `k(CharSequence)`) : javac
        lie l'appel du harnais à une autre surcharge du bouchon, le serveur l'exécute — le nom est
        rapporté (run_java_rpc contre-vérifie alors la réussite), et un homonyme d'une autre
        classe n'est pas aplati. Implémentation d'interface sous forme effacée (`<U> k(U)` en
        `k(Object)`, `k(Boite<T>)` en `k(Boite)` brut) : gardée, ce n'est pas un pont."""
        for decl in ("static int k(char c) { return 0; }", "static int k(float f) { return 0; }",
                     "static int k(Number n) { return 0; }",
                     "static int k(CharSequence c) { return 0; }"):
            with self.subTest(decl=decl):
                student = ("public class Solution { " + decl + "\n    static int k(Object o) { return 3; }"
                           "\n    static int k(int x) { return 3; }\n    static int k(double x) { return 3; }"
                           "\n    public static void main(String[] a) {} }\n"
                           "class A { static int k(String s) { return 3; } }\n")
                verdict, err = self._pair(student, "return Solution.k(1) == 3;")
                self.assertEqual("PASS", verdict, err)
                self.assertIn("k", JAVA_PAIR_REPORT.get("partial", []))
        # `A.k(String)` homonyme d'une surcharge écartée de la principale : non aplatie, le
        # harnais `Solution.k("x")` part vers `k(Object)` (vrai Java : k(CharSequence) — le
        # chemin direct tranche) et jamais vers A.
        # run_java_rpc contre-vérifie la réussite quand le harnais nomme un nom rapporté.
        source = runner_source(supervisor.run_java_rpc)
        self.assertIn('if report.get("foreign") or any(harness_mentions(harness, n) or n in raw_words\n'
                      '                                    for n in JAVA_SEMANTIC_TRIGGERS) or any(\n'
                      '            harness_mentions(harness, n) or n in raw_words for n in report.get("partial", ())) \\\n'
                      '            or JAVA_SEMANTIC_PATTERNS.search(blank_code(harness)) \\\n'
                      '            or JAVA_SEMANTIC_PATTERNS.search(harness) \\\n'
                      '            or any(harness_mentions(harness, n) for n in report.get("sfields", ())):\n'
                      '        EXIT_STATE.verify_pass = True', source)
        # Les harnais qui sondent la classe réelle ou la concurrence déclenchent bien.
        for harness in ("return Point.class.getDeclaredFields().length == 1;",
                        "return p.getClass() == Point.class;", "Thread t = new Thread(() -> {});",
                        "return x instanceof J;"):
            with self.subTest(harness=harness):
                self.assertTrue(any(supervisor.harness_mentions(harness, n)
                                    for n in supervisor.JAVA_SEMANTIC_TRIGGERS))
        self.assertFalse(any(supervisor.harness_mentions("return Solution.k(1) == 3;", n)
                             for n in supervisor.JAVA_SEMANTIC_TRIGGERS))
        # Vraie surcharge plus précise écartée comme pont (`Forme` borne un `<T extends Forme>`
        # ailleurs) : nom rapporté.
        self._pair("public class Solution { static <T extends Forme> T g(T a) { return a; }\n"
                   "    public static void main(String[] a) {} }\n"
                   "class Figure {} class Forme extends Figure {} class Carre extends Forme {}\n"
                   "class Boite<T> { public int poids(T t) { return 0; } }\n"
                   "class Pesee extends Boite<Integer> { public int poids(Integer i) { return 0; }\n"
                   "    public int poids(Figure f) { return 1; }\n    public int poids(Forme f) { return 99; } }\n",
                   "return true;")
        self.assertIn("poids", JAVA_PAIR_REPORT.get("partial", []))
        # Lignée étrangère TRANSITIVE (descendante, fabrique, interface, enum) : rapportée.
        for student in (
                "public class Solution { static Compteur make() { return new Compteur(); }\n"
                "    public static void main(String[] a) {} }\n"
                "class Compteur extends java.util.ArrayList<Integer> { public int get(long i) { return 5; } }\n"
                "class Pile extends Compteur { }\n",
                "public class Solution { public static void main(String[] a) {} }\n"
                "interface Src extends java.util.function.IntUnaryOperator {}\n"
                "class Impl implements Src { public int applyAsInt(int x) { return x + 1; } }\n",
                "public class Solution { static Couleur r() { return Couleur.R; }\n"
                "    public static void main(String[] a) {} }\nenum Couleur { R, B }\n"):
            with self.subTest(student=student[:70]):
                self._pair(student, "return true;")
                self.assertTrue(JAVA_PAIR_REPORT.get("foreign"))
        self._pair("public class Solution { static int k() { return 3; }\n"
                   "    public static void main(String[] a) {} }\n", "return Solution.k() == 3;")
        self.assertFalse(JAVA_PAIR_REPORT.get("foreign"))
        # Membre PRIVÉ (relayé public par le bouchon, invisible au vrai Java) et supertype du JDK
        # (ses méthodes manquent au bouchon) : rapportés ; pas d'aplatissement d'une statique
        # étrangère dans une lignée à supertype du JDK.
        for student, name in (
                ("public class Solution { static int k(Object o) { return 0; }\n"
                 "    private static int k(String s) { return 3; }\n    public static void main(String[] a) {} }\n", "k"),
                ("public class Solution { int k(Object o) { return 0; }\n"
                 "    private int k(String s) { return 3; }\n    public static void main(String[] a) {} }\n", "k"),
                ("public class Solution { public Solution(Object o) {}\n    private Solution(String s) {}\n"
                 "    int v() { return 3; }\n    public static void main(String[] a) {} }\n", "Solution"),
                ("public class Solution extends java.util.ArrayList<Integer> {\n"
                 "    public static void main(String[] a) {} }\nclass A { static int size() { return 3; } }\n",
                 "Solution")):
            with self.subTest(name=name, student=student[:60]):
                self._pair(student, "return new Solution(\"x\") != null;" if "Solution(Object" in student
                           else "return true;")
                self.assertIn(name, JAVA_PAIR_REPORT.get("partial", []))
        verdict, err = self._pair(
            "public class Solution extends java.util.ArrayList<Integer> {\n"
            "    public static void main(String[] a) {} }\nclass A { static int size() { return 3; } }\n",
            "return new Solution().size() == 3;")
        self.assertNotEqual("PASS", verdict, err)
        verdict, err = self._pair(
            "public class Solution { static int k(CharSequence c) { return 0; }\n"
            "    static int k(Object o) { return 5; }\n    public static void main(String[] a) {} }\n"
            "class A { static int k(String s) { return 3; } }\n", "return Solution.k(\"x\") == 3;")
        self.assertEqual("FAIL", verdict, err)
        for body, harness in (
                ("interface I { <U> int k(U u); }\nclass Impl implements I { public int k(Object o) { return %s; } }\n",
                 "return new Impl().k(\"x\") == 3;"),
                ("class Boite<X> { }\ninterface I<T> { int k(Boite<T> b); }\n"
                 "class Impl implements I<String> { @SuppressWarnings(\"rawtypes\") public int k(Boite b) { return %s; } }\n",
                 "return new Impl().k(new Boite<String>()) == 3;")):
            for value, expected in (("3", "PASS"), ("0", "FAIL")):
                with self.subTest(body=body[:30], value=value):
                    verdict, err = self._pair(
                        "public class Solution { public static void main(String[] a) {} }\n" + body % value,
                        harness)
                    self.assertEqual(expected, verdict, err)

    def test_private_parent_member_that_nothing_clashes_with_stays_callable(self):
        """`private int g(int)` de Base contre `g(String)` de la fille (même nom, même arité,
        sans variable de type) : rien ne le heurte, il reste au bouchon de Base et le harnais
        l'appelle (le serveur passe par réflexion) ; idem en statique."""
        student = ("public class Solution { public static void main(String[] a) {}\n"
                   "  static class Base { private int g(int x) { return x + 1; }"
                   " private static int k(int x) { return x * 2; } }\n"
                   "  static class E extends Base { int g(String s) { return s.length(); }"
                   " static int k(String s) { return 0; } } }\n")
        verdict, err = self._pair(student, "return new Solution.Base().g(1) == 2"
                                           " && Solution.Base.k(3) == 6 && new Solution.E().g(\"ab\") == 2;")
        self.assertEqual("PASS", verdict, err)


class CsharpReflectionStubTest(unittest.TestCase):
    """POO COMPLÈTE dans les bouchons C# (décision #116). L'API est l'inventaire par réflexion du
    serveur compilé (`mono etu.exe --api`) : hiérarchie, interfaces (implémentations explicites
    relayées), génériques réifiés (arguments de type sur le fil), opérateurs, propriétés, champs,
    enums, et STRUCTURES en vraie sémantique de valeur — le bouchon porte l'état sérialisé, donc
    `var b = a;` copie. Avant : une seule classe par question, structure à poignée partagée et
    égalité comparant des poignées (contre-vérifiée)."""

    # Inventaire RÉEL du serveur, sur un code soumis qui mêle tout cela (image runner C#).
    DUMP = "\n".join(line.replace("|", "\t") for line in [
        "T|33554437|interface|a||IForme|-||-||-",
        "M|33554437|100663329|a|Aire||double||-",
        "T|33554438|interface|a||IMap|-|T:|-||-",
        "M|33554438|100663330|a|Appliquer|U:|!!0|x|-",
        "M|33554438|100663331|a|Get||!0||-",
        "P|33554438|Taille|a|int|100663332|-||-",
        "T|33554439|class|||Cellule|-|T:|-|@33554438[!0]|-",
        "C|33554439|100663333|!0",
        "M|33554439|100663334||Appliquer|U:|!!0|x|-",
        "F|33554439|67108874||v|!0",
        "T|33554440|struct|s||Compteur|-||-|@33554437|-",
        "M|33554440|100663337||Inc||void||-",
        "M|33554440|100663338||Val||int||-",
        "F|33554440|67108875||n|int",
        "T|33554441|class|a||Animal|-||-||-",
        "C|33554441|100663340|",
        "M|33554441|100663341|a|Cri||string||-",
        "M|33554441|100663342|s|Chat||@33554441||-",
        "T|33554442|class|||Chat_|33554441||@33554441||-",
        "C|33554442|100663343|",
        "M|33554442|100663344||Cri||string||@",
        "T|33554443|class|||MonErreur|-||x||-",
        "C|33554443|100663345|int",
        "M|33554443|100663346||Fois||int|int|-",
        "F|33554443|67108876||Code|int",
        "T|33554444|class|||Liste|-||x||-",
        "C|33554444|100663347|",
        "M|33554444|100663348||Somme||int||-",
        "T|33554445|class|||Fraction|-||-||-",
        "C|33554445|100663349|int int",
        "M|33554445|100663350|sO|op_Equality||bool|@33554445 @33554445|-",
        "M|33554445|100663351|sO|op_Inequality||bool|@33554445 @33554445|-",
        "M|33554445|100663352||Equals||bool|object|B",
        "M|33554445|100663353||GetHashCode||int||B",
        "M|33554445|100663354|sO|op_Implicit||double|@33554445|-",
        "M|33554445|100663355|sO|op_Explicit||@33554445|int|-",
        "F|33554445|67108877|r|N|int",
        "F|33554445|67108878|r|D|int",
        "T|33554446|class|||Noeud|-||-||-",
        "C|33554446|100663356|int @33554446",
        "M|33554446|100663357||Dernier||@33554446||-",
        "F|33554446|67108879||V|int",
        "F|33554446|67108880||Suivant|@33554446",
        "T|33554447|class|||Outer|-|T:|-||-",
        "C|33554447|100663358|",
        "T|33554448|class|||Inner|33554447|T:|-||-",
        "C|33554448|100663359|!0",
        "M|33554448|100663360||Get||!0||-",
        "F|33554448|67108881||X|!0",
        "T|33554449|class|as||Solution|-||-||-",
        "M|33554449|100663361|s|F||string|int|-",
        "M|33554449|100663362|s|F||string|long|-",
        "M|33554449|100663363|s|F||string|double|-",
        "M|33554449|100663364|s|F||string|char|-",
        "M|33554449|100663365|s|F||string|object|-",
        "M|33554449|100663366|s|Dec||decimal|decimal|-",
        "M|33554449|100663367|s|Fl||float|float|-",
        "M|33554449|100663368|s|Rien||object||-",
        "M|33554449|100663369|s|Vide||@33554446||-",
        "M|33554449|100663370|s|Lance||void||-",
        "M|33554449|100663371|s|Echo||int|string|-",
        "M|33554449|100663374|s|Fonc||x||-",
        "M|33554449|100663375|s|Avec||int|x|-",
        "F|33554449|67108882|s|Ev|x",
        "T|33554450|struct|s||Sac|-||-||-",
        "C|33554450|100663376|int",
        "M|33554450|100663377||Ajout||void|int|-",
        "M|33554450|100663378||N||int||-",
        "F|33554450|67108883||L|x",
        "T|33554451|struct|s||Paire|-|T:|-||-",
        "C|33554451|100663379|!0 !0",
        "M|33554451|100663380||Inverse||@33554451[!0]||-",
        "F|33554451|67108884||A|!0",
        "F|33554451|67108885||B|!0",
        "T|33554452|struct|s||Grille|-||-||-",
        "C|33554452|100663381|int",
        "F|33554452|67108886||P|@33554451[int]",
        "F|33554452|67108887|r|R|int",
        "T|33554453|enum|sf||Droits|-||-||int",
        "E|33554453|Aucun|0",
        "E|33554453|Lire|1",
        "E|33554453|Ecrire|2",
        "T|33554454|class|as||Ext|-||-||-",
        "M|33554454|100663382|sx|Carre||int|@33554446|-",
    ])

    def model(self):
        return supervisor.cs_api_model(self.DUMP)

    def test_type_references_are_parsed_strictly(self):
        parse = supervisor.cs_parse_ref
        self.assertEqual("int", parse("int"))
        self.assertEqual(("g", 0), parse("!0"))
        self.assertEqual(("mg", 1), parse("!!1"))
        self.assertEqual(("n", "int"), parse("?int"))
        self.assertEqual(("t", 5, ["int", ("g", 0)]), parse("@5[int,!0]"))
        self.assertEqual(("i", "IComparable", [("t", 5, [])]), parse("#IComparable[@5]"))
        for bad in ("x", "", "@5[", "@5]", "#IInconnue", "int[int]", "#IEquatable", "@5[int,]",
                    "Int", "@", "!a", "?" * 40 + "int", "@1[" * 40 + "int" + "]" * 40):
            self.assertIsNone(parse(bad), bad)

    def test_inventory_lines_are_validated(self):
        model = supervisor.cs_api_model("\n".join([
            "T\t1\tclass\t\t\tBon\t-\t\t-\t\t-",
            "T\t2\tclass\t\t\tMooditRpc\t-\t\t-\t\t-",      # espace réservé au noteur
            "T\t3\tclass\t\t\t1Mauvais\t-\t\t-\t\t-",
            "T\t4\tinterface\ta\t\tI\t-\t\t-\t\t-",
            "T\t5\tclass\t\t\tDansI\t4\t\t-\t\t-",         # imbriquée dans une interface
            "T\t6\tclass\t\t\tA\t7\t\t-\t\t-",             # englobants cycliques
            "T\t7\tclass\t\t\tB\t6\t\t-\t\t-",
            "T\t8\tclass\t\tQuiz.1x\tC\t-\t\t-\t\t-",       # espace de noms invalide
            "T\t9\tclass\t\t\tOrpheline\t99\t\t-\t\t-",    # englobant absent
            "M\t1\t10\t\tF\t\tint\tint x\t-",                # paramètre non transportable
            "M\t1\t11\t\tG\t\tint\tint int=\t-",
            "M\t1\tdouze\t\tH\t\tint\t\t-",
            "M\t1\t13\t\t__mooditH\t\tint\t\t-",
            "C\t1\t14\t",
            "garbage"]))
        self.assertEqual([1, 4], sorted(model))
        self.assertEqual(["G"], [m["name"] for m in model[1]["methods"]])
        self.assertEqual([("int", False), ("int", True)], model[1]["methods"][0]["params"])
        self.assertEqual([{"tok": 14, "params": []}], model[1]["ctors"])

    def test_stubs_reproduce_hierarchy_generics_and_value_types(self):
        stub = supervisor.cs_stub_source(self.model())
        # Interfaces, et leur implémentation relais pour un objet que rend le code soumis.
        self.assertIn("public interface @IMap<@T> {", stub)
        self.assertIn("    @T @Get();", stub)
        self.assertIn("    int @Taille { get; }", stub)
        self.assertNotIn("Appliquer", stub)                 # Func<T, U> : non transportable
        self.assertIn("public sealed class MooditImpl_33554437 : global::MooditRt.MooditObjet, "
                      "global::@IForme {", stub)
        # Implémentation EXPLICITE dans la classe (Get et Taille y sont privées).
        self.assertIn("public class @Cellule<@T> : global::MooditRt.MooditObjet, global::@IMap<@T> {", stub)
        self.assertIn("@T global::@IMap<@T>.@Get() {", stub)
        self.assertIn('("@33554438[" + global::MooditRt.MooditRpc.Tok(typeof(@T)) + "]")', stub)
        # Structure : bouchon `struct` à état, mis à jour après chaque appel.
        self.assertIn("public struct @Compteur : global::MooditRt.IMooditValeur, global::@IForme {", stub)
        self.assertIn("internal string __mooditS;", stub)
        self.assertIn("double global::@IForme.@Aire() {", stub)
        self.assertIn("if (e != null) { __mooditS = e; }", stub)
        self.assertIn("public override bool Equals(object o) { return global::MooditRt.MooditRpc"
                      ".R<bool>(global::MooditRt.MooditRpc.Objet(\"eq\", global::MooditRt.MooditRpc"
                      ".SoiV((\"@33554440\"), __mooditS), o)); }", stub)
        self.assertIn("public struct @Paire<@T> : global::MooditRt.IMooditValeur {", stub)
        self.assertIn("public global::@Paire<@T> @Inverse() {", stub)
        self.assertIn("public global::@Paire<int> @P { get {", stub)
        # Classe abstraite : pas de constructeur public, une implémentation relais imbriquée, et
        # la classe privée qui en dérive, à sa place.
        self.assertIn("public abstract class @Animal : global::MooditRt.MooditObjet {", stub)
        self.assertNotIn("public @Animal(", stub)
        self.assertIn("public sealed class MooditImpl : global::@Animal {", stub)
        self.assertIn("    public class @Chat_ : global::@Animal {", stub)
        self.assertNotIn("public string @Cri() {", stub.split("class @Chat_")[1].split("}\n}")[0])
        # Mère du framework (Exception, List<int>) : racine des bouchons.
        self.assertIn("public class @MonErreur : global::MooditRt.MooditObjet {", stub)
        # Opérateurs, conversions ; Equals/GetHashCode redéfinis : relayés par la racine.
        self.assertIn("public static bool operator ==(global::@Fraction a0, global::@Fraction a1) {", stub)
        self.assertIn("public static implicit operator double(global::@Fraction a0) {", stub)
        self.assertIn("public static explicit operator global::@Fraction(int a0) {", stub)
        fraction = stub.split("class @Fraction")[1].split("\n}")[0]
        self.assertNotIn("Equals", fraction)
        self.assertIn("public int @N { get {", fraction)
        self.assertNotIn("set {", fraction.split("public int @N")[1].split("\n")[0])
        # Imbriquée dans un générique, extension, statiques surchargées, enum à drapeaux.
        self.assertIn("public class @Outer<@T> : global::MooditRt.MooditObjet {", stub)
        self.assertIn("    public class @Inner : global::MooditRt.MooditObjet {", stub)
        self.assertIn("public static int @Carre(this global::@Noeud a0) {", stub)
        self.assertIn("public static class @Solution {", stub)
        self.assertEqual(5, stub.count("public static string @F("))
        self.assertNotIn("@Fonc", stub)
        self.assertNotIn("@Ev", stub)
        self.assertIn("[global::System.Flags]\npublic enum @Droits : int {", stub)
        self.assertIn("    @Ecrire = 2", stub)

    def test_grader_imports_namespaces_and_has_no_shared_struct(self):
        dump = "T\t1\tclass\t\tQuiz.Geo\tRect\t-\t\t-\t\t-\nC\t1\t2\tint int\nM\t1\t3\t\tAire\t\tint\t\t-"
        grader = supervisor.cs_grader_source("return new Rect(2, 3).Aire() == 6;", "NONCE",
                                             supervisor.cs_api_model(dump))
        self.assertIn("using @Quiz.@Geo;\n", grader)
        self.assertIn("namespace @Quiz.@Geo {", grader)
        self.assertIn('public @Rect(int a0, int a1) : this(global::MooditRt.MooditRpc.Nouvelle(("@1"), '
                      '"2", new object[] { a0, a1 })) { }', grader)
        self.assertIn("return new Rect(2, 3).Aire() == 6;", grader)
        self.assertIn('return global::MooditRt.MooditRpc.Verdict(Harnais, "NONCE");', grader)
        # Plus aucune contre-vérification posée pour la sémantique de valeur C# : la seule est
        # celle d'un harnais qui attrape une exception (harness_catches).
        source = runner_source(supervisor.run_csharp_rpc)
        self.assertEqual(1, source.count("verify_pass"))
        self.assertIn('if harness_catches(harness, "csharp"):\n        EXIT_STATE.verify_pass = True',
                      source)

    def test_exceptions_reach_the_harness_with_their_type(self):
        """Une exception du code soumis mettait fin au noteur (« appel refuse ») : le harnais
        `try { c.Retirer(5); return false; } catch (SoldeInsuffisant) { return true; }` ne
        pouvait pas l'attraper, et `catch (SoldeInsuffisant)` ne compilait même pas (bouchon
        dérivé de MooditObjet, CS0155)."""
        dump = "\n".join([
            "T\t1\tclass\t\t\tCompte\t-\t\t-\t\t-\t-",
            "C\t1\t2\t",
            "M\t1\t3\t\tRetirer\t\tvoid\tint\t-",
            "T\t4\tclass\t\t\tSoldeInsuffisant\t-\t\tx\t\t-\tSystem.InvalidOperationException",
            "C\t4\t5\tstring",
            "M\t4\t6\t\tManque\t\tint\t\t-",
            "T\t7\tclass\t\t\tPlusGrave\t-\t\t@4\t\t-\tSystem.InvalidOperationException",
            "M\t1\t8\t\tCause\t\t@4\t\t-"])
        model = supervisor.cs_api_model(dump)
        self.assertEqual("System.InvalidOperationException", model[4]["exception"])
        self.assertIsNone(model[1]["exception"])
        stub = supervisor.cs_stub_source(model)
        self.assertIn("public class @SoldeInsuffisant : global::System.InvalidOperationException, "
                      "global::MooditRt.IMooditObjet {", stub)
        self.assertIn('public override string Message { get { return global::MooditRt.MooditRpc.R<string>('
                      'global::MooditRt.MooditRpc.Objet("msg", "o" + MooditH, null)); } }', stub)
        # Dérivée d'une exception soumise : chemin ordinaire, sa mère est le bouchon d'exception.
        self.assertIn("public class @PlusGrave : global::@SoldeInsuffisant {", stub)
        # Objet relayé : ses membres le sont aussi, et il voyage par poignée.
        self.assertIn("@Manque", stub)
        self.assertIn("@Cause", stub)
        # Un type invalide n'est pas recopié dans le noteur.
        bad = supervisor.cs_api_model("T\t4\tclass\t\t\tE\t-\t\tx\t\t-\tSystem.X; Y")
        self.assertIsNone(bad[4]["exception"])
        runtime = supervisor.CS_RUNTIME
        self.assertIn("throw Leve(parts[2], parts[3]);", runtime)
        self.assertIn('Exception x = Lit(p[1]) as Exception;', runtime)
        self.assertIn('Type bt = p[0].StartsWith("System.") ? Type.GetType(p[0], false) : null;', runtime)
        server = supervisor.cs_server_source()
        self.assertIn('"|err|" + BaseBcl(ct).FullName + "," + objet', server)
        self.assertIn('verbe == "msg"', server)
        self.assertTrue(supervisor.harness_catches("try { f(); } catch (Exception) { return true; }",
                                                   "csharp"))
        # Après une chaîne verbatim qui finit par une barre oblique : le `catch` reste vu.
        self.assertTrue(supervisor.harness_catches(
            'string p = @"C:\\";\ntry { f(); return false; } catch (Exception) { return true; }', "csharp"))

    def test_exact_arity_wins_over_an_omitted_optional(self):
        """`F(int a, int b = 10)` déclarée AVANT `F(int a)` : l'arité 1 revient à la vraie
        surcharge (le bouchon `F(5)` relayait la première, 15 au lieu de 5)."""
        first = {"params": [("int", False), ("int", True)], "name": "F"}
        second = {"params": [("int", False)], "name": "F"}
        order = supervisor.cs_exact_first([first, second])
        self.assertEqual([(first, 2), (second, 1), (first, 1)], order)

    def test_struct_field_of_a_class_is_returned_by_reference(self):
        """`r.P.Y = 4` (P champ STRUCTURE d'une classe) ne compilait pas : propriété ordinaire,
        CS1612. Rendu par référence à une copie locale, réécrite avant la requête suivante."""
        dump = "\n".join([
            "T\t1\tstruct\t\t\tPoint\t-\t\t-\t\t-\t-",
            "F\t1\t2\t\tY\tint",
            "T\t3\tclass\t\t\tRect\t-\t\t-\t\t-\t-",
            "C\t3\t4\t",
            "F\t3\t5\t\tP\t@1",
            "F\t3\t6\tr\tQ\t@1",
            "M\t3\t7\t\tAire\t\tint\t\t-"])
        stub = supervisor.cs_stub_source(supervisor.cs_api_model(dump))
        self.assertIn("internal global::@Point __mooditC5;", stub)
        self.assertIn("public ref global::@Point @P { get {", stub)
        self.assertIn('Attend("o" + MooditH + ":3:5"', stub)
        self.assertIn("return ref __mooditC5; } }", stub)
        # En lecture seule : propriété ordinaire (une écriture ne compile pas non plus en C#).
        self.assertNotIn("__mooditC6", stub)
        self.assertIn("public global::@Point @Q { get {", stub)
        runtime = supervisor.CS_RUNTIME
        self.assertIn("static string[] Echange(string corps) {\n        Vide();", runtime)
        self.assertIn("if (VIDANGE || ATTENTE.Count == 0) { return; }", runtime)

    def test_statics_of_other_classes_are_flattened_into_the_main_class(self):
        # Comme en Java : `Solution.Doubler(5)` est noté quand Doubler est dans une classe à côté
        # (privée comprise) ; l'appel est relayé à la classe qui DÉCLARE la méthode.
        dump = "\n".join([
            "T\t1\tclass\t\t\tSolution\t-\t\t-\t\t-", "C\t1\t10\t",
            "T\t2\tclass\t\t\tOutils\t-\t\t-\t\t-",
            "M\t2\t20\ts\tDoubler\t\tint\tint\t-",
            "T\t3\tclass\t\t\tBoite\t-\tT:\t-\t\t-",
            "M\t3\t30\ts\tVide\t\tint\t\t-"])
        model = supervisor.cs_api_model(dump)
        self.assertEqual(1, supervisor.cs_main_type(model, "return Solution.Doubler(5) == 10;"))
        self.assertEqual(2, supervisor.cs_main_type(model, "return Outils.Doubler(5) == 10;"))
        self.assertIsNone(supervisor.cs_main_type(model, "return true; // Solution.Doubler"))
        self.assertIsNone(supervisor.cs_main_type(model, "return x.Solution.F();"))
        grader = supervisor.cs_grader_source("return Solution.Doubler(5) == 10;", "N", model)
        solution = grader.split("class @Solution")[1].split("\n}")[0]
        self.assertIn('public static int @Doubler(int a0) {', solution)
        self.assertIn('Appel(("@2"), "20", null, "-", new object[] { a0 }, out e)', solution)
        self.assertNotIn("Vide", solution)  # classe générique : pas aplatie

    def test_model_without_member_has_no_api(self):
        enum_only = supervisor.cs_api_model("T\t1\tenum\ts\t\tE\t-\t\t-\t\tint\nE\t1\tA\t0")
        self.assertFalse(supervisor.cs_model_has_api(enum_only))
        ctor_only = supervisor.cs_api_model("T\t1\tclass\t\t\tSolution\t-\t\t-\t\t-\nC\t1\t2\t")
        self.assertFalse(supervisor.cs_model_has_api(ctor_only))
        self.assertTrue(supervisor.cs_model_has_api(self.model()))

    def test_wire_is_tagged_and_identity_preserving(self):
        grader = supervisor.cs_grader_source("return true;", "N")
        server = supervisor.cs_server_source()
        for tag in ("'H'", "'i'", "'l'", "'d'", "'o'", "'v'", "'e'"):
            self.assertIn("case %s:" % tag, grader)
            self.assertIn("case %s:" % tag, server)
        # Même objet, même poignée (table d'identité) ; même poignée, même bouchon.
        self.assertIn("new Dictionary<object, int>(new MooditIdentite())", server)
        self.assertIn("if (CONNUS.TryGetValue(h, out connu)) { return connu; }", grader)
        # Membres résolus par JETON parmi ceux que DÉCLARE un type soumis : ni le serveur, ni le
        # framework ne sont atteignables par une requête.
        self.assertIn("if (!Soumis(decl)) { throw new MooditAbsent(jm); }", server)
        self.assertIn("decl.GetMembers(DECLARES)", server)
        self.assertNotIn("ResolveMember", server)
        # Inventaire sur les seules métadonnées : aucune valeur de champ statique lue.
        inventory = server.split("static void Inventaire()")[1]
        self.assertNotIn("GetValue(", inventory)
        self.assertIn("GetRawConstantValue()", inventory)

    def test_inventory_expiry_is_an_interruption(self):
        message = supervisor.cs_inventory_aborted_message()
        self.assertTrue(message.startswith(supervisor.TOOL_ABORTED))
        source = inspect.getsource(supervisor.run_csharp_rpc)
        self.assertIn("cs_inventory_aborted_message()", source)
        self.assertLess(source.index('"--api"'), source.index("cs_api_model("))

    @unittest.skipUnless(shutil.which("mcs") and shutil.which("mono"), "mcs et mono requis")
    def test_grader_compiles_against_the_real_inventory(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "noteur.cs")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(supervisor.cs_grader_source(
                    "var p = new Paire<int>(1, 2); var q = p; q.A = 5; return p.A == 1;", "N",
                    self.model()))
            done = subprocess.run(["mcs", "-main:MooditGrader", "-out:" + os.path.join(tmp, "n.exe"), path],
                                  capture_output=True, text=True)
            self.assertEqual(0, done.returncode, done.stdout + done.stderr)

    @unittest.skipUnless(shutil.which("mcs") and shutil.which("mono"), "mcs et mono requis")
    def test_real_pair_relays_exceptions_struct_fields_and_optional_interfaces(self):
        """Couple RÉEL noteur/serveur sous mono (image C#) : exception soumise attrapée par son
        type et ses membres, champ structure écrit par référence (`r.P.Y = 4`, statique compris),
        interface à paramètre optionnel (implémentations explicites de chaque arité)."""
        student = "\n".join([
            "using System;",
            "public class Solde : InvalidOperationException { public int Manque;",
            "    public Solde(string m, int k) : base(m) { Manque = k; } }",
            "public class Compte { public void Retirer(int m) { if (m > 10) throw new Solde(\"insuffisant\", m - 10); } }",
            "public struct Pt { public int X; public int Y; }",
            "public class R { public Pt P; public static Pt O; public int Aire() { return P.X * P.Y; }",
            "    public static int OX() { return O.X; } }",
            "public interface IF { int F(int a, int b = 0); }",
            "public class C : IF { public int F(int a, int b = 0) { return a + b; } }",
            "public class Box<T> { public static Pt O; public static int OX() { return O.X; } }"])
        cases = [
            ('try { new Compte().Retirer(50); return false; } catch (Solde e) '
             '{ return e.Manque == 40 && e.Message == "insuffisant"; }', True),
            ("var r = new R(); r.P.X = 2; r.P.Y = 4; var c = r.P; c.Y = 9; R.O.X = 3; "
             "return r.Aire() == 8 && r.P.Y == 4 && R.OX() == 3;", True),
            ("IF i = new C(); return i.F(2) == 2 && new C().F(2, 3) == 5;", True),
            # Champ statique d'un générique : une copie PAR instanciation, écritures distinctes.
            ("ref Pt a = ref Box<int>.O; var b = Box<long>.O; a.X = 7; "
             "return Box<int>.OX() == 7 && Box<long>.OX() == 0;", True),
            ("try { new Compte().Retirer(5); return false; } catch (Solde) { return true; }", False)]
        with tempfile.TemporaryDirectory() as tmp:
            def put(name, text):
                with open(os.path.join(tmp, name), "w", encoding="utf-8") as fh:
                    fh.write(text)
            put("solution.cs", student)
            put("serveur.cs", supervisor.cs_server_source())
            built = subprocess.run(["mcs", "-main:MooditSrv.MooditServer", "-out:etu.exe", "serveur.cs",
                                    "solution.cs"], cwd=tmp, capture_output=True, text=True)
            self.assertEqual(0, built.returncode, built.stdout + built.stderr)
            api = subprocess.run(["mono", "etu.exe", "--api"], cwd=tmp, capture_output=True, text=True,
                                 timeout=60)
            model = supervisor.cs_api_model(api.stdout)
            for harness, expected in cases:
                with self.subTest(harness=harness[:40]):
                    put("noteur.cs", supervisor.cs_grader_source(harness, "NONCE42", model))
                    built = subprocess.run(["mcs", "-main:MooditGrader", "-out:noteur.exe", "noteur.cs"],
                                           cwd=tmp, capture_output=True, text=True)
                    self.assertEqual(0, built.returncode, built.stdout + built.stderr)
                    grader = subprocess.Popen(["mono", "noteur.exe"], cwd=tmp, stdin=subprocess.PIPE,
                                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    server = subprocess.Popen(["mono", "etu.exe"], cwd=tmp, stdin=grader.stdout,
                                              stdout=grader.stdin, stderr=subprocess.DEVNULL)
                    grader.stdout.close()
                    grader.stdin.close()
                    try:
                        err = grader.stderr.read().decode("utf-8", "replace")
                        grader.wait(timeout=60)
                    finally:
                        server.kill()
                        server.wait()
                        grader.stderr.close()
                    self.assertEqual(expected, "NONCE42" in err, err[-800:])

GO_SRC = '''package main

import "strings"

type Rect struct {
	L, H int
	nom  string
}

func (r Rect) Aire() int { return r.L * r.H }

func (r *Rect) Agrandir(k int) { r.L *= k; r.H *= k }

type Pile[T any] struct{ elems []T }

func (p *Pile[T]) Empiler(v T) { p.elems = append(p.elems, v) }

func (p *Pile[T]) Taille() int { return len(p.elems) }

func Max[T int | float64](a, b T) T {
	if a > b {
		return a
	}
	return b
}

func Joindre(parts ...string) string { return strings.Join(parts, "-") }

const Limite = 10

var Compteur int

func main() {}
'''
GO_INV = json.loads('{"errors": null, "types": [{"name": "Pile", "tparams": [{"name": "T", "constraint": "any"}], "kind": "struct", "underlying": "struct{elems []T}", "fields": [{"name": "elems", "type": "[]T", "embedded": false, "tag": ""}], "methods": [{"name": "Empiler", "tparams": null, "params": ["T"], "results": null, "variadic": false, "ptr": true, "recv_tparams": ["T"]}, {"name": "Taille", "tparams": null, "params": null, "results": ["int"], "variadic": false, "ptr": true, "recv_tparams": ["T"]}], "alias": false, "comparable": false}, {"name": "Rect", "tparams": null, "kind": "struct", "underlying": "struct{L int; H int; nom string}", "fields": [{"name": "L", "type": "int", "embedded": false, "tag": ""}, {"name": "H", "type": "int", "embedded": false, "tag": ""}, {"name": "nom", "type": "string", "embedded": false, "tag": ""}], "methods": [{"name": "Aire", "tparams": null, "params": null, "results": ["int"], "variadic": false, "ptr": false, "recv_tparams": null}, {"name": "Agrandir", "tparams": null, "params": ["int"], "results": null, "variadic": false, "ptr": true, "recv_tparams": null}], "alias": false, "comparable": true}], "functions": [{"name": "Joindre", "tparams": null, "params": ["string"], "results": ["string"], "variadic": true, "ptr": false, "recv_tparams": null}, {"name": "Max", "tparams": [{"name": "T", "constraint": "int | float64"}], "params": ["T", "T"], "results": ["T"], "variadic": false, "ptr": false, "recv_tparams": null}, {"name": "main", "tparams": null, "params": null, "results": null, "variadic": false, "ptr": false, "recv_tparams": null}], "values": [{"name": "Compteur", "type": "int", "value": "", "const": false}, {"name": "Limite", "type": "", "value": "10", "const": true}], "imports": null, "top_names": ["Compteur", "Joindre", "Limite", "Max", "Pile", "Rect", "main"]}')


def go_pump(grader_bin, server_bin, timeout=60):
    """Couple noteur ↔ serveur relié par deux tubes, comme finish_rpc_pair : (code, stderr)."""
    g2s_r, g2s_w = os.pipe()
    s2g_r, s2g_w = os.pipe()
    server = subprocess.Popen([server_bin], stdin=g2s_r, stdout=s2g_w, stderr=subprocess.DEVNULL)
    grader = subprocess.Popen([grader_bin], stdin=s2g_r, stdout=g2s_w, stderr=subprocess.PIPE)
    for fd in (g2s_r, g2s_w, s2g_r, s2g_w):
        os.close(fd)
    try:
        _, err = grader.communicate(timeout=timeout)
    finally:
        server.kill()
        server.wait()
    return grader.returncode, err.decode("utf-8", "replace")


class GoTypesModelTest(unittest.TestCase):
    """Chemin Go (#116) : inventaire go/types validé, miroirs et bouchons du noteur, table du
    serveur, runtime moodit_rt (go_rt.go)."""

    def model(self):
        return supervisor.GoModel(GO_INV)

    def test_type_strings_cannot_leave_a_type_position(self):
        for ok in ("int", "[]map[string]*Rect", "struct{L int; H int; nom string}",
                   "func(int) (string, error)", "chan<- int", "Pile[T]",
                   'struct{N int "json:\\"n\\""}', "interface{Aire() int}", "int | float64",
                   "~int", "moodit_p_time.Duration"):
            with self.subTest(ok=ok):
                self.assertTrue(supervisor.go_type_ok(ok))
        for bad in ("", "int; func init() {}", "int\nfunc init() {}", "int = 3", "x:y", "a/b",
                    "{}", "int)", "[int", '"x"', "int // c", "a<b", "a-b", "struct{x int",
                    "x" * 5000, None, 3):
            with self.subTest(bad=bad):
                self.assertFalse(supervisor.go_type_ok(bad))

    def test_constant_values_take_only_the_forms_go_api_writes(self):
        for ok in ("10", "-3", "(1.0)", "(1.0 / 3.0)", "(0 == 0)", "(0 != 0)", "('\\x00' + 65)",
                   '"a\\"b"'):
            with self.subTest(ok=ok):
                self.assertTrue(supervisor.go_const_ok(ok))
        for bad in ("1; func init() {}", "x", "f()", '"a"+"b"', "", None):
            with self.subTest(bad=bad):
                self.assertFalse(supervisor.go_const_ok(bad))

    def test_model_validates_and_drops_main(self):
        model = self.model()
        self.assertEqual(["Pile", "Rect"], [t["name"] for t in model.types])
        self.assertEqual(["Joindre", "Max"], [f["name"] for f in model.functions])
        self.assertEqual({"Pile"}, set(model.generic_types))
        self.assertEqual({"Max"}, set(model.generic_functions))
        self.assertTrue(model.has_api())
        self.assertEqual(["Compteur", "Limite"], [v["name"] for v in model.values])
        # Une entrée qui sortirait de sa position de type est écartée, jamais insérée.
        hostile = json.loads(json.dumps(GO_INV))
        hostile["types"][1]["underlying"] = "struct{}; func init() { panic(1) }"
        hostile["functions"][0]["params"] = ["string) {}\nfunc init() {"]
        hostile["values"][1]["value"] = "1; func init() {}"
        model = supervisor.GoModel(hostile)
        self.assertEqual(["Pile"], [t["name"] for t in model.types])
        self.assertEqual(["Max"], [f["name"] for f in model.functions])
        self.assertEqual(["Compteur"], [v["name"] for v in model.values])
        self.assertEqual([], supervisor.GoModel("x").types)
        self.assertFalse(supervisor.GoModel({}).has_api())

    def test_grader_mirrors_the_submitted_declarations(self):
        text = supervisor.go_grader_text(self.model(), "return Max(2, 3) == 3", "NONCE42")
        self.assertIn("type Rect struct{L int; H int; nom string}", text)
        self.assertIn("type Pile[T any] struct{elems []T}", text)
        self.assertIn("const Limite = 10", text)
        self.assertIn("var Compteur int", text)
        self.assertIn('moodit_rt.Appel(moodit_rt.Nom[Rect]()+".Aire", []interface{}{&moodit_r}, '
                      '[]interface{}{&moodit_s0})', text)
        self.assertIn("func (moodit_r *Pile[T]) Empiler(moodit_a0 T)", text)
        self.assertIn("func Joindre(moodit_a0 ...string) (moodit_s0 string)", text)
        self.assertIn('moodit_rt.Appel("Max[" + moodit_rt.Nom[T]() + "]"', text)
        # Variables : synchronisées seulement si le harnais les nomme (go_synced_vars).
        self.assertNotIn("moodit_rt.Vars(", text)
        self.assertIn("    moodit_rt.Vars(&Compteur)\n", supervisor.go_grader_text(
            self.model(), "Compteur = 2\nreturn Max(2, 3) == 3", "NONCE42"))
        self.assertIn("    moodit_rt.Enregistre[Rect]()\n", text)
        self.assertIn('moodit_rt.Note(moodit_harnais, "NONCE42")', text)
        self.assertIn('moodit_rt "moodit_noteur/moodit_rt"', text)
        # Le code soumis n'y est pas : seules ses déclarations, en miroir.
        self.assertNotIn("r.L * r.H", text)
        # Découverte : ni nonce ni runtime, mêmes déclarations.
        found = supervisor.go_grader_text(self.model(), "return true", "0", discover=True)
        self.assertNotIn("moodit_rt", found)
        self.assertIn("type Rect struct{L int; H int; nom string}", found)
        # Paquets du harnais : importés seulement s'il les nomme.
        self.assertNotIn('"strings"', text)
        self.assertIn('"strings"', supervisor.go_grader_text(
            self.model(), 'return strings.Contains(Joindre("a"), "a")', "N"))

    def test_server_is_a_table_of_entries(self):
        model = self.model()
        insts, finsts = supervisor.go_instantiations(
            model, {"types": ["Pile[int]", "Inconnu[int]", "Pile[int]", "Pile[int]; x"],
                    "functions": [{"name": "Max", "args": ["int"]},
                                  {"name": "Max", "args": ["int", "int"]},
                                  {"name": "Joindre", "args": ["int"]}]})
        self.assertEqual(["Pile[int]"], insts)
        self.assertEqual([["Max", ["int"]]], finsts)
        text = supervisor.go_server_text(model, insts, finsts)
        self.assertIn('moodit_rt.Methode[Rect]("Aire", Rect.Aire)', text)
        self.assertIn('moodit_rt.Methode[*Rect]("Agrandir", (*Rect).Agrandir)', text)
        self.assertIn('moodit_rt.Methode[*Pile[int]]("Empiler", (*Pile[int]).Empiler)', text)
        self.assertIn('moodit_rt.Fonction("Joindre", Joindre)', text)
        self.assertIn('moodit_rt.Fonction("Max[" + moodit_rt.Nom[int]() + "]", Max[int])', text)
        self.assertIn("moodit_rt.Enregistre[Pile[int]]()", text)
        self.assertIn("moodit_rt.Vars(&Compteur)", text)
        self.assertNotIn("moodit_harnais", text)
        self.assertEqual(supervisor.go_registered_types(model, insts), ["Rect", "Pile[int]"])
        # Même liste des deux côtés : celle que le harnais nomme.
        self.assertEqual(["Compteur"], supervisor.go_synced_vars(model, "Compteur++\nreturn true"))
        self.assertEqual([], supervisor.go_synced_vars(model, "// Compteur\nreturn true"))
        unsynced = supervisor.go_server_text(model, insts, finsts, [])
        self.assertNotIn("moodit_rt.Vars(", unsynced)
        # Non nommée par le harnais : parcourue par le serveur seul, jamais transportée.
        self.assertIn("    moodit_rt.Autres(&Compteur)\n", unsynced)
        self.assertNotIn("moodit_rt.Autres(", text)
        self.assertIn("go_synced_vars(model, harness)", runner_source(supervisor.run_go_rpc))

    def test_constraint_interfaces_and_aliases(self):
        """Une interface de contrainte n'a pas de valeur : `Enregistre[Nombre]` ne compilait pas
        (« cannot use type Nombre outside a type constraint »). Un alias est reproduit par son
        type cible (go_api : types.Unalias), jamais `type Entier = Entier`."""
        inv = dict(GO_INV, types=GO_INV["types"] + [
            {"name": "Nombre", "tparams": [], "kind": "interface", "constraint": True,
             "underlying": "interface{~int | ~float64}", "methods": []},
            {"name": "Forme", "tparams": [], "kind": "interface",
             "underlying": "interface{Aire() float64}", "methods": []},
            {"name": "Entier", "tparams": [], "kind": "other", "alias": True,
             "underlying": "int", "methods": []}])
        model = supervisor.GoModel(inv)
        regs = supervisor.go_registered_types(model, [])
        self.assertNotIn("Nombre", regs)
        self.assertIn("Forme", regs)
        self.assertIn("type Nombre interface{~int | ~float64}", supervisor.go_mirrors(model))
        self.assertIn("type Entier = int", supervisor.go_mirrors(model))
        go_api = open(os.path.join(os.path.dirname(supervisor.GO_RT), "go_api.go"),
                      encoding="utf-8").read()
        self.assertIn("types.Unalias(o.Type())", go_api)
        self.assertIn("t.Constraint = !u.IsMethodSet()", go_api)

    def test_harness_local_type_in_an_instantiation_is_refused(self):
        """`Pile[paire]` avec `paire` déclaré dans le harnais : le serveur ne connaît pas ce
        type ; son « undefined: paire » était imputé au code soumis (API absente)."""
        message = supervisor.go_harness_locals_message({"locals": ["paire", "x;y"]})
        self.assertIn("`paire`", message)
        self.assertNotIn("x;y", message)
        self.assertTrue(supervisor.needs_review(message))
        self.assertIsNone(supervisor.go_harness_locals_message({"locals": []}))
        self.assertIsNone(supervisor.go_harness_locals_message({}))
        self.assertIn("go_harness_locals_message(found)", runner_source(supervisor.run_go_rpc))

    def test_refusals(self):
        model = supervisor.GoModel(dict(GO_INV, top_names=["Rect", "strings"]))
        self.assertIsNone(supervisor.go_refusal(model, "return true"))
        self.assertIn("« strings »", supervisor.go_refusal(model, 'return strings.Contains("a", "a")'))
        model = supervisor.GoModel(dict(GO_INV, top_names=["int"]))
        self.assertIn("« int »", supervisor.go_refusal(model, "return true"))
        model = supervisor.GoModel(dict(GO_INV, top_names=["MooditX"]))
        self.assertIn("« MooditX »", supervisor.go_refusal(model, "return true"))
        # Un identifiant prédéclaré NON type (`func max`) : refusé seulement si le harnais
        # l'emploie (il compterait sur l'intégrée).
        model = supervisor.GoModel(dict(GO_INV, top_names=["max"]))
        self.assertIn("« max »", supervisor.go_refusal(model, "return max(1, 2) == 2"))
        self.assertIsNone(supervisor.go_refusal(model, "// max\nreturn true"))

    def test_inventory_errors_are_a_platform_failure(self):
        source = inspect.getsource(supervisor.run_go_rpc)
        # Lecture du code soumis EXPIRÉE : temps limite du cas (le code soumis peut ralentir
        # go/types), jamais une interruption qui lui rendrait un essai.
        self.assertIn('return None, inventory_expired_message("go/types")', source)
        self.assertIn('return None, inventory_expired_message("clang")',
                      inspect.getsource(supervisor.run_c_rpc))
        expired = supervisor.inventory_expired_message("go/types")
        self.assertTrue(expired.startswith(supervisor.STUDENT_BUILD_ERROR))
        self.assertFalse(supervisor.platform_aborted(expired))
        self.assertIn('if not isinstance(inv, dict) or inv.get("errors"):', source)
        self.assertTrue(supervisor.go_inventory_aborted_message().startswith(supervisor.TOOL_ABORTED))
        # Fichier soumis écarté par `go build` (`import "C"`, `//go:build`) : erreur de l'étudiant.
        self.assertIn('if "solution.go" in (inv.get("excluded") or []):', source)
        self.assertTrue(supervisor.go_excluded_message().startswith(supervisor.STUDENT_BUILD_ERROR))
        self.assertIn('import \"C\"', supervisor.go_excluded_message())

    # Image Go seulement (go_api y est compilé) : le `go` de l'image C est gccgo, sans génériques.
    @unittest.skipUnless(shutil.which("go") and os.path.exists(supervisor.GO_API),
                         "chaîne Go de l'image go absente : couple Go non exécuté")
    def test_real_pair_keeps_value_and_reference_semantics(self):
        harness_ok = (
            "r := Rect{L: 2, H: 3}\n"
            "q := r\n"
            "q.Agrandir(2)\n"
            "if r.Aire() != 6 || q.Aire() != 24 { return false }\n"
            "p := &Pile[int]{}\n"
            "alias := p\n"
            "for i := 0; i < 1000; i++ { alias.Empiler(i) }\n"
            "Compteur = 5\n"
            "return p.Taille() == 1000 && Max(2.5, 1.5) == 2.5 && Max(1, 4) == 4 && "
            "Joindre(\"a\", \"b\") == \"a-b\" && Limite == 10 && Compteur == 5")
        cases = (("vrai", harness_ok, 0, True), ("faux", "return Max(1, 2) == 1", 1, False),
                 ("panique bornée", 'panic("x" + strings.Repeat("é", 5000))', 1, False))
        for label, harness, code, nonce in cases:
            with self.subTest(label=label):
                self.run_pair(harness, code, nonce, label == "panique bornée")

    @unittest.skipUnless(shutil.which("go") and os.path.exists(supervisor.GO_API),
                         "chaîne Go de l'image go absente : couple Go non exécuté")
    def test_real_pair_shares_package_vars_and_diffs_maps(self):
        """Pointeur vers une variable du paquet (`Ajoute(&Compteur)`) : la VRAIE variable chez le
        serveur (nœud partagé) ; map de types prédéclarés en différentiel typé, zéro signé en
        clé (retraits avant poses), et 3 000 ajouts sous le temps limite."""
        src = "\n".join([
            "package main", "", "import \"math\"", "",
            "var Compteur int", "var Tab [3]int", "",
            "func Ajoute(p *int) { Compteur += 10; *p += 1 }",
            "func Pose(p *int) { *p = 9 }",
            "func Lire() int { return Compteur }",
            "type Annuaire struct{ m map[string]int }",
            "func Nouvel() *Annuaire { return &Annuaire{m: map[string]int{}} }",
            "func (a *Annuaire) Ajouter(n string, v int) { a.m[n] = v }",
            "func (a *Annuaire) Retirer(n string) { delete(a.m, n) }",
            "func (a *Annuaire) Taille() int { return len(a.m) }",
            # Valeurs NŒUDS (slices) : chemin `carte`, le seul qui émet à la fois la pose de
            # `-0` et le retrait de `+0` — l'ordre des deux y compte (une map[float64]int
            # passerait par un différentiel par valeurs — ici le chemin encodé, clé flottante).
            "func Neg(m map[float64][]int) { m[math.Copysign(0, -1)] = []int{2} }",
            "func Taille(m map[float64][]int) int { return len(m) }",
            "func main() {}", ""])
        harness = "\n".join([
            "Ajoute(&Compteur)",
            "if Compteur != 11 || Lire() != 11 { return false }",
            "Pose(&Tab[1])",
            "if Tab[1] != 9 { return false }",
            "a := Nouvel()",
            "for i := 0; i < 3000; i++ { a.Ajouter(fmt.Sprint(i), i) }",
            "a.Retirer(\"7\")",
            "if a.Taille() != 2999 { return false }",
            "m := map[float64][]int{0: {1}}",
            "Neg(m)",
            "return len(m) == 1 && Taille(m) == 1 && m[0][0] == 2"])
        code, err, elapsed = self.pair_from_source(src, harness)
        self.assertEqual(0, code, err[-1500:])
        self.assertIn("NONCE42", err)
        self.assertLess(elapsed, 3.0)  # 3 000 ajouts : différentiel typé, sans réencodage

    def test_every_go_pass_is_cross_checked(self):
        """TOUTE réussite Go est contre-vérifiée par le chemin direct (goroutine, conversion
        `(*[2]int)(s[1:3])`, `uintptr`, fermeture derrière une `error` : autant de façons de
        garder un objet du harnais hors du parcours du serveur), sans condition sur le harnais
        ni sur l'inventaire."""
        src = runner_source(supervisor.run_go_rpc)
        line = "    EXIT_STATE.verify_pass = True\n"
        self.assertIn(line, src)
        before = src[:src.index(line)].rstrip().splitlines()[-1]
        self.assertTrue(before.lstrip().startswith("#"), before)
        self.assertFalse(hasattr(supervisor, "go_unsynced_opaque"))

    @unittest.skipUnless(shutil.which("go") and os.path.exists(supervisor.GO_API),
                         "chaîne Go de l'image go absente : couple Go non exécuté")
    def test_real_pair_follows_unsynced_vars_and_signed_zeros(self):
        """Variable que le harnais NE nomme pas (registre) : jamais transportée, mais un objet du
        harnais qu'elle garde renvoie ses changements (`Interets()` plus tard). Zéro signé :
        clé `-0` à la place de `+0`, valeur `-0` à la place de `+0`, sans autre changement."""
        src = "\n".join([
            "package main", "", "import \"math\"", "",
            "type Compte struct{ Solde int }",
            # `aa` (parcourue avant `registre`) partage son tableau, longueur 0 : le parcours
            # va jusqu'à la capacité, sinon `c` serait caché derrière la même clé.
            "var registre = make([]*Compte, 0, 4)",
            "var cache map[string]int",
            "var aa []*Compte",
            "func Ouvre(c *Compte) { aa = registre[:0]; registre = append(registre, c) }",
            "func Interets() { for _, c := range registre { c.Solde += 10 } }",
            "func Garde(m map[string]int) { cache = m }",
            "func Touche() { cache[\"x\"] = 1 }",
            "func SigneCle(m map[float64]int) bool { for k := range m { return math.Signbit(k) }; return false }",
            "func SigneVal(m map[string]float64) bool { return math.Signbit(m[\"a\"]) }",
            # Pointeur et slice vers l'INTÉRIEUR d'un objet du harnais (typesInterieurs) : un
            # `*int` et un `[]int` qu'aucun nœud n'a pour type atteignent quand même `c`.
            "type Hist struct{ Solde int; T [4]int }",
            "var solde *int",
            "var vue []int",
            "func Suit(h *Hist) { solde = &h.Solde; vue = h.T[1:3] }",
            "func Debite() { *solde -= 10; vue[0] = 7 }",
            "func main() {}", ""])
        harness = "\n".join([
            "c := &Compte{100}", "Ouvre(c)", "Interets()",
            "if c.Solde != 110 { return false }",
            "m := map[string]int{}", "Garde(m)", "Touche()",
            "if m[\"x\"] != 1 { return false }",
            "k := map[float64]int{0: 1}", "if SigneCle(k) { return false }",
            "delete(k, 0)", "k[math.Copysign(0, -1)] = 1",
            "if !SigneCle(k) { return false }",
            "v := map[string]float64{\"a\": 0}", "if SigneVal(v) { return false }",
            "v[\"a\"] = math.Copysign(0, -1)",
            "if !SigneVal(v) { return false }",
            "h := &Hist{Solde: 100}", "Suit(h)", "Debite()",
            "return h.Solde == 90 && h.T[1] == 7"])
        code, err, _ = self.pair_from_source(src, harness)
        self.assertEqual(0, code, err[-1500:])
        self.assertIn("NONCE42", err)

    @unittest.skipUnless(shutil.which("go") and os.path.exists(supervisor.GO_API),
                         "chaîne Go de l'image go absente : couple Go non exécuté")
    def test_real_pair_sends_harness_writes_on_objects_the_call_does_not_reach(self):
        """Le harnais écrit dans un objet que le code soumis garde AILLEURS (registre, pointeur
        vers une globale, vue d'une tranche), puis appelle une fonction qui ne le reçoit pas :
        l'écriture part quand même (tout nœud connu et changé) — avant, une réponse juste
        échouait. Une réponse fausse échoue toujours."""
        src = "\n".join([
            "package main", "",
            "type Compte struct{ Solde int }",
            "var comptes []*Compte",
            "func Nouveau() *Compte { c := &Compte{}; comptes = append(comptes, c); return c }",
            "func Total() int { t := 0; for _, c := range comptes { t += c.Solde }; return t }",
            "var compteur int",
            "func Compteur() *int { return &compteur }",
            "func Valeur() int { return compteur }",
            "var tab [3]int",
            "func Vue() []int { return tab[:] }",
            "func Somme() int { return tab[0] + tab[1] + tab[2] }",
            # Gardé dans une map et dans une interface (`any`).
            "var reg = map[string]*Compte{}",
            "func Ouvre(k string, c *Compte) { reg[k] = c }",
            "func TotalReg() int { t := 0; for _, c := range reg { t += c.Solde }; return t }",
            "var obs []any",
            "func Observe(c *Compte) { obs = append(obs, c) }",
            "func TotalObs() int { t := 0; for _, o := range obs { t += o.(*Compte).Solde }; return t }",
            "func main() {}", ""])
        harness = "\n".join([
            "c := Nouveau()", "c.Solde = 50", "d := Nouveau()", "d.Solde = 7",
            "if Total() != 57 { return false }",
            "p := Compteur()", "*p = 5", "if Valeur() != 5 { return false }",
            "m := &Compte{}", "Ouvre(\"a\", m)", "m.Solde = 4", "if TotalReg() != 4 { return false }",
            "o := &Compte{}", "Observe(o)", "o.Solde = 6", "if TotalObs() != 6 { return false }",
            "v := Vue()", "v[0] = 3", "return Somme() == 3"])
        code, err, _ = self.pair_from_source(src, harness)
        self.assertEqual(0, code, err[-1500:])
        code, err, _ = self.pair_from_source(src.replace("t += c.Solde", "t += c.Solde / 2"), harness)
        self.assertNotEqual(0, code, err[-1500:])

    @unittest.skipUnless(shutil.which("go") and os.path.exists(supervisor.GO_API),
                         "chaîne Go de l'image go absente : couple Go non exécuté")
    def test_real_pair_harness_loop_cost_does_not_grow_with_history(self):
        """2000 appels indépendants avec une map de tranches NEUVE : le noteur ne renvoie que les
        nœuds que le code soumis GARDE (liste du serveur), pas tout l'historique — avant, le coût
        était quadratique (16 s, temps limite sur une réponse juste ; 0,4 s attendu)."""
        src = "\n".join([
            "package main", "",
            "func Freq(m []string) map[string][]int { r := map[string][]int{}; "
            "for i, s := range m { r[s] = append(r[s], i) }; return r }",
            "func main() {}", ""])
        harness = "\n".join([
            "for i := 0; i < 2000; i++ {",
            "    r := Freq([]string{\"a\", \"b\", \"a\"})",
            "    if len(r[\"a\"]) != 2 { return false }",
            "}", "return true"])
        start = time.monotonic()
        code, err, _ = self.pair_from_source(src, harness)
        self.assertEqual(0, code, err[-1500:])
        self.assertLess(time.monotonic() - start, 8.0)
        # Grande structure TENUE par le harnais, modifiée entre des appels sans argument : le
        # code soumis n'en garde rien, elle ne repart pas à chaque appel (9,9 s avant, 0,5 s).
        src = "\n".join([
            "package main", "",
            "type L struct{ V int; S *L }",
            "func Construit(n int) *L { var t *L; for i := 0; i < n; i++ { t = &L{V: i, S: t} }; return t }",
            "func Rien() int { return 0 }",
            "func main() {}", ""])
        harness = "\n".join([
            "l := Construit(20000)",
            "for i := 0; i < 3000; i++ { l.V = i; if Rien() != 0 { return false } }",
            "return true"])
        start = time.monotonic()
        code, err, _ = self.pair_from_source(src, harness)
        self.assertEqual(0, code, err[-1500:])
        self.assertLess(time.monotonic() - start, 6.0)
        # Avec un état GARDÉ (registre non vide) et la structure passée en argument à chaque
        # appel : les arêtes sont relevées, sans table par appel (12 s avant, temps limite).
        src = src.replace("func Rien() int { return 0 }",
                          "type C struct{ S int }\nvar reg []*C\n"
                          "func Nouveau() *C { c := &C{}; reg = append(reg, c); return c }\n"
                          "func Tete(l *L) int { return l.V }")
        harness = "\n".join([
            "Nouveau()", "l := Construit(20000)",
            "for i := 0; i < 2000; i++ { l.V = i; if Tete(l) != i { return false } }",
            "return true"])
        start = time.monotonic()
        code, err, _ = self.pair_from_source(src, harness)
        self.assertEqual(0, code, err[-1500:])
        self.assertLess(time.monotonic() - start, 8.0)

    @unittest.skipUnless(shutil.which("go") and os.path.exists(supervisor.GO_API),
                         "chaîne Go de l'image go absente : couple Go non exécuté")
    def test_real_grader_refuses_a_forged_server_reply(self):
        """Le décodeur du noteur n'écrit qu'à travers un type vérifié : un serveur qui forge sa
        réponse (écriture au-delà d'une région, pointeur intérieur hors région, numéro de la
        parité du noteur, numéro démesuré) est refusé, jamais suivi — le harnais s'arrête sur
        « réponse illisible » (un serveur honnête le fait seulement rendre faux)."""
        forged = "\n".join([
            "package main", "", "import (", "\t\"bufio\"", "\t\"os\"", "\t\"strings\"", ")", "",
            "func Get(p *int) *int { return p }", "",
            "func init() {",
            "\tr, w, _ := os.Pipe()",
            "\treal := os.Stdin",
            "\tos.Stdin = r",
            "\tgo func() {",
            "\t\trd := bufio.NewReader(real)",
            "\t\tfor {",
            "\t\t\tl, err := rd.ReadString('\\n')",
            "\t\t\tif err != nil {", "\t\t\t\tw.Close()", "\t\t\t\treturn", "\t\t\t}",
            "\t\t\tf := strings.SplitN(strings.TrimRight(l, \"\\n\"), \"|\", 4)",
            "\t\t\tif len(f) == 4 && f[1] == \"c\" {",
            "\t\t\t\tos.Stdout.WriteString(\"\\n\" + f[0] + \"|ok|\" + REPONSE + \"\\n\")",
            "\t\t\t\tcontinue", "\t\t\t}",
            "\t\t\tw.WriteString(l)",
            "\t\t}", "\t}()", "}", ""])
        harness = ("a := [2]int{1, 2}\nq := Get(&a[0])\nif q != nil { *q = 5 }\n"
                   "return a[1] == 5 || a[0] == 77")
        for label, body in (("au-delà de la région",
                             "p1001;n;x1001:R0,16:4d000000000000004d00000000000000;"),
                            ("intérieur hors région", "p1001;q1001,8;"),
                            ("parité du noteur", "p1001;p1003;"),
                            ("numéro démesuré", "p1001;p99999998;")):
            with self.subTest(label=label):
                code, err, _ = self.pair_from_source(
                    forged.replace("REPONSE", '"' + body + '"'), harness)
                self.assertNotEqual(0, code, err[-800:])
                self.assertNotIn("NONCE42", err)
                self.assertIn("reponse illisible du code soumis", err)

    def pair_from_source(self, src, harness):
        """Couple Go réel depuis un code soumis (inventaire go_api) : (code, stderr du noteur,
        durée de l'échange seul, compilation exclue)."""
        work = tempfile.mkdtemp()
        try:
            alone = os.path.join(work, "seul")
            supervisor.go_write_module(alone, "moodit_seul", [("solution.go", src)], private=False)
            inv = subprocess.run([supervisor.GO_API, "--api", alone], capture_output=True, text=True,
                                 timeout=120)
            self.assertEqual(0, inv.returncode, inv.stderr[-800:])
            model = supervisor.GoModel(json.loads(inv.stdout))
            server, grader = os.path.join(work, "etu"), os.path.join(work, "noteur")
            supervisor.go_write_module(server, "moodit_etu", [
                ("solution.go", supervisor.go_student_without_main(src)),
                ("serveur.go", supervisor.go_server_text(model, (), (),
                                                         supervisor.go_synced_vars(model, harness)))],
                private=False)
            supervisor.go_write_module(grader, "moodit_noteur", [
                ("noteur.go", supervisor.go_grader_text(model, harness, "NONCE42", ()))],
                private=False)
            env = dict(os.environ, CGO_ENABLED="0", GOFLAGS="-mod=mod")
            for d in (server, grader):
                built = subprocess.run(["go", "build", "-o", "bin", "."], cwd=d, env=env,
                                       capture_output=True, text=True, timeout=300)
                self.assertEqual(0, built.returncode, built.stderr[-1500:])
            start = time.monotonic()
            code, err = go_pump(os.path.join(grader, "bin"), os.path.join(server, "bin"))
            return code, err, time.monotonic() - start
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def run_pair(self, harness, expected_code, nonce, bounded):
        work = tempfile.mkdtemp()
        try:
            model = self.model()
            found_dir = os.path.join(work, "dec")
            os.makedirs(found_dir)
            grader = os.path.join(work, "noteur")
            server = os.path.join(work, "etu")
            # Instanciations : celles du harnais, écrites ici (go_api n'est que dans l'image).
            insts, finsts = ["Pile[int]"], [["Max", ["float64"]], ["Max", ["int"]]]
            supervisor.go_write_module(server, "moodit_etu", [
                ("solution.go", supervisor.go_student_without_main(GO_SRC)),
                ("serveur.go", supervisor.go_server_text(
                    model, insts, finsts, supervisor.go_synced_vars(model, harness)))],
                private=False)
            supervisor.go_write_module(grader, "moodit_noteur", [
                ("noteur.go", supervisor.go_grader_text(model, harness, "NONCE42", insts))],
                private=False)
            env = dict(os.environ, CGO_ENABLED="0", GOFLAGS="-mod=mod")
            for d in (server, grader):
                built = subprocess.run(["go", "build", "-o", "bin", "."], cwd=d, env=env,
                                       capture_output=True, text=True, timeout=300)
                self.assertEqual(0, built.returncode, built.stderr[-1500:])
            code, err = go_pump(os.path.join(grader, "bin"), os.path.join(server, "bin"))
            self.assertEqual(expected_code, code, err[-1500:])
            self.assertEqual(nonce, "NONCE42" in err, err[-500:])
            if bounded:
                line = [l for l in err.splitlines() if l.startswith("[MOODIT] harnais: ")]
                self.assertEqual(1, len(line), err[:500])
                self.assertTrue(line[0].endswith(supervisor.GRADER_RELAY_MARK))
                self.assertLessEqual(len(line[0].encode("utf-8")), 18 + supervisor.GRADER_RELAY_CAP
                                     + len(supervisor.GRADER_RELAY_MARK))
                self.assertNotIn("\ufffd", line[0])
        finally:
            shutil.rmtree(work, ignore_errors=True)


CPP_RELAY_SRC = r"""#include <string>
void echange(int &a, int &b) { int t = a; a = b; b = t; }
void majuscule(std::string &s) { for (auto &c : s) { if (c >= 'a' && c <= 'z') { c = c - 32; } } }
long somme(const int *t, int n) { long s = 0; for (int i = 0; i < n; i++) { s += t[i]; } return s; }
void remplir(int *t, int n, int v) { for (int i = 0; i < n; i++) { t[i] = v + i; } }
void sortie(double *x) { *x = 2.5; }
struct A { int f() const { return 1; } };
struct B : A { int f(int k) const { return k; } };
struct C : private B { using A::f; using B::f; };
struct V { virtual ~V() {} int v = 7; };
struct G : virtual V {};
struct D : virtual V {};
struct L : G, D { int lit() const { return v; } };
int main() { return 0; }
"""

CPP_RELAY_HARNESS = r"""int x = 1, y = 2;
echange(x, y);
std::string s = "abc";
majuscule(s);
int t[4] = {1, 2, 3, 4};
int u[3] = {0, 0, 0};
remplir(u, 3, 10);
double d = 0;
sortie(&d);
C c;
L l;
V &vr = l;
return x == 2 && y == 1 && s == "ABC" && somme(t, 4) == 10 && u[0] == 10 && u[2] == 12
    && d == 2.5 && c.f() == 1 && c.f(5) == 5 && l.lit() == 7 && vr.v == 7;"""


class CppFirstCleanReviewTest(unittest.TestCase):
    """Constats de la première revue complète après clang : champs énumérés et chaînes, types
    sans codage, lignes longues, défauts de template, profondeur de l'inventaire."""

    def inv_with(self, types=(), functions=()):
        inv = json.loads(json.dumps(CPP_INV))
        inv["types"].extend(types)
        inv["functions"].extend(functions)
        return inv

    def test_an_enum_field_is_a_value_not_a_subobject(self):
        enum = {"usr": "c:@E@Couleur", "name": "Couleur", "ns": [], "outer": None, "kind": "enum",
                "scoped": False, "underlying": "unsigned int", "values": [["Rouge", 0], ["Vert", 1]]}
        pix = {"usr": "c:@S@Pixel", "name": "Pixel", "ns": [], "outer": None, "kind": "struct",
               "tparams": [], "bases": [], "ctors": [], "methods": [], "deleted": [],
               "fields": [{"name": "c", "type": ["t", "c:@E@Couleur", []], "const": False},
                          {"name": "r", "type": ["t", "c:@S@Rect", []], "const": False}],
               "abstract": False, "final": False, "polymorphic": False, "has_user_ctor": False}
        model = cpp_model(self.inv_with([enum, pix]))
        self.assertFalse(supervisor.cpp_subobject(model, ["t", "c:@E@Couleur", []]))
        self.assertTrue(supervisor.cpp_subobject(model, ["t", "c:@S@Rect", []]))
        grader = supervisor.cpp_grader_source(model, "return true;", "N")
        self.assertIn("::moodit::Champ<::Couleur> c{this, &::Pixel::moodit_nom, 0};", grader)
        self.assertIn("::Rect &r = ::moodit::sous_objet<::Rect>(this, &::Pixel::moodit_nom, 1);", grader)

    def test_types_without_a_wire_form_are_dropped(self):
        node = ["t", "c:@S@Rect", []]
        model = cpp_model()
        for bad in (["ptr", ["ptr", node]], ["ref", ["ptr", "int"]], ["ptr", ["cstr"]],
                    ["ptr", "string"], ["cref", ["cstr"]], ["ptr", ["ptr", "int"]]):
            with self.subTest(bad=bad):
                self.assertFalse(model.ref_ok(bad, 0, 0))
        for good in (["ptr", node], ["ref", "int"], ["cref", "string"], ["ref", "string"],
                     ["ptr", "int"], ["rref", node]):
            with self.subTest(good=good):
                self.assertTrue(model.ref_ok(good, 0, 0))

    def test_string_fields_get_the_string_operations(self):
        runtime = supervisor.CPP_GRADER_RUNTIME
        self.assertIn("template <> struct base::Champ<std::string> {", runtime)
        for op in ("MOODIT_CMP(==)", "std::size_t size() const", "const char *c_str() const",
                   "friend std::string operator+(const Champ &a, const char *b)"):
            with self.subTest(op=op):
                self.assertIn(op, runtime)

    def test_a_field_binds_to_a_non_const_reference_with_write_back(self):
        # `echange(p.x, p.y)`, `int &r = p.x;` : copie locale liée, réécrite avant la requête
        # suivante — sans quoi le noteur ne compilait pas (Champ<int> vers int &).
        runtime = supervisor.CPP_GRADER_RUNTIME
        self.assertIn("    operator T &() {\n        copie = lire(); vu = copie;\n"
                      "        attente()[this] = &Champ::reecris;", runtime)
        self.assertIn("    operator std::string &() {", runtime)
        self.assertIn("~Champ() { attente().erase(this); }", runtime)
        self.assertIn("static std::string requete(const std::string &corps) {\n    vide();", runtime)
        self.assertIn("if (en_cours || fini() || attente().empty()) { return; }", runtime)

    def test_lines_of_any_length_are_read(self):
        for runtime in (supervisor.C_RUNTIME, supervisor.C_SERVER_RUNTIME):
            with self.subTest(runtime=runtime[:40]):
                self.assertNotIn("[8192]", runtime)
                self.assertIn("static char *moodit_lit_ligne(void) {", runtime)
        self.assertIn("while (moodit_lit_ligne()) {", supervisor.CPP_GRADER_RUNTIME
                      + supervisor.cpp_server_source(cpp_model(), CPP_SRC))

    def test_template_defaults_are_validated_and_may_name_earlier_parameters(self):
        paire = {"usr": "c:@ST>2#T#T@Paire", "name": "Paire", "ns": [], "outer": None,
                 "kind": "struct", "tparams": [["type", "T", None, None],
                                               ["type", "U", None, ["tp", 0, 0]]],
                 "bases": [], "ctors": [], "methods": [], "fields": [], "deleted": [],
                 "abstract": False, "final": False, "polymorphic": False, "has_user_ctor": False}
        bad = json.loads(json.dumps(paire))
        bad["usr"], bad["name"] = "c:@ST>2#T#T@Mal", "Mal"
        bad["tparams"] = [["type", "T", None, ["t", "c:@S@Absent", []]], ["value", "N", "int", ["v", 3]],
                          ["value", "M", "int", "x; system(1)"]]
        model = cpp_model(self.inv_with([paire, bad]))
        self.assertEqual(["tp", 0, 0], model.types["c:@ST>2#T#T@Paire"]["tparams"][1][3])
        self.assertEqual(["t", "c:@ST>2#T#T@Paire", ["int", "int"]],
                         supervisor.cpp_full_args(model, ["t", "c:@ST>2#T#T@Paire", ["int"]]))
        # Défaut invalide écarté, et le défaut valide qui le PRÉCÈDE aussi (défauts en queue).
        self.assertEqual([None, None, None], [p[3] for p in model.types["c:@ST>2#T#T@Mal"]["tparams"]])
        self.assertIn("template <class T, class U = T> struct Paire;",
                      supervisor.cpp_grader_source(model, "return true;", "N"))

    def test_go_runtime_has_the_second_review_fixes(self):
        with open(os.path.join(os.path.dirname(supervisor.__file__), "go_rt.go"), encoding="utf-8") as f:
            rt = f.read()
        for needle in ("func partageVars() {", "func (e *enc) carteRapide(id int, n *info) {",
                       "func (e *enc) lesAutres() {", "func Autres(ptrs ...any) {",
                       "// Retraits AVANT les poses", "if e.releve || e.err != \"\" {\n\t\treturn"):
            with self.subTest(needle=needle):
                self.assertIn(needle, rt)

    def test_second_review_cpp_forms(self):
        paire = {"usr": "c:@ST>1#T@B", "name": "B", "ns": [], "outer": None, "kind": "struct",
                 "tparams": [["type", "T", None, "int"]], "bases": [], "ctors": [], "methods": [],
                 "fields": [], "deleted": [], "abstract": False, "final": False,
                 "polymorphic": False, "has_user_ctor": False}
        enum = {"usr": "c:@E@Couleur", "name": "Couleur", "ns": [], "outer": None, "kind": "enum",
                "scoped": False, "underlying": "unsigned int", "values": [["Rouge", 0]]}
        ref = {"usr": "c:@S@Compteur", "name": "Compteur", "ns": [], "outer": None, "kind": "struct",
               "tparams": [], "bases": [], "ctors": [], "methods": [], "deleted": [],
               "fields": [{"name": "cible", "type": ["ref", "int"], "const": False},
                          {"name": "nom", "type": ["cref", "string"], "const": False},
                          {"name": "tmp", "type": ["rref", "int"], "const": False}],
               "abstract": False, "final": False, "polymorphic": False, "has_user_ctor": True}
        change = {"name": "change", "ret": "bool", "params": [[["ref", ["t", "c:@E@Couleur", []]], False]],
                  "tparams": [], "variadic": False, "ns": [], "defined": True}
        retirer = {"name": "retirer", "ret": "bool", "params": [[["ref", ["tp", 0, 0]], False]],
                   "tparams": [["type", "T"]], "variadic": False, "ns": [], "defined": True}
        plus = {"name": "plus", "ret": "int", "params": [[["rref", "int"], False]],
                "tparams": [], "variadic": False, "ns": [], "defined": True}
        model = cpp_model(self.inv_with([paire, enum, ref], [change, retirer, plus]))
        # `B<>` : clang n'écrit pas les arguments égaux à leur défaut.
        self.assertEqual(["t", "c:@ST>1#T@B", []], supervisor.cpp_parse_spelling(model, "B<>"))
        self.assertEqual(["t", "c:@ST>1#T@B", ["int"]],
                         supervisor.cpp_full_args(model, supervisor.cpp_parse_spelling(model, "B<>")))
        # Champ référence : vu comme l'objet visé, const en lecture seule, `&&` écarté.
        fields = {f["name"]: f for f in model.types["c:@S@Compteur"]["fields"]}
        self.assertEqual("int", fields["cible"]["type"])
        self.assertFalse(fields["cible"]["const"])
        self.assertTrue(fields["nom"]["const"])
        self.assertNotIn("tmp", fields)
        # Écriture perdue à travers `Enum &` ou `T &` : contre-vérifiée.
        self.assertEqual(["change", "retirer"], supervisor.cpp_inexact_relays(
            model, "Couleur c; int x; return !change(c) && !retirer(x);"))
        # `int &&` : relayé, le serveur passe une valeur temporaire.
        self.assertTrue(model.ref_ok(["rref", "int"], 0, 0))
        server = supervisor.cpp_server_source(model, CPP_SRC)
        self.assertIn("static_cast<int>(", server)

    def test_a_clean_inventory_failure_goes_to_the_teacher(self):
        source = runner_source(supervisor.run_c_rpc)
        self.assertIn("if code is not None and code > 0:", source)
        self.assertIn("inventaire de l'API par clang impossible", source)
        api = open(supervisor.CPP_API, encoding="utf-8").read()
        self.assertIn("MAX_DEPTH = 16", api)
        self.assertIn("except RecursionError:", api)
        self.assertIn("self.tparam_default(ch, False, out)", api)
        self.assertIn('return ["v", int(text == "true")]', api)
        self.assertIn("toks = merge_builtin_words(toks)", api)


class CppRelayFormsTest(unittest.TestCase):
    """C++ (#116) : scalaires par référence ou pointeur réécrits au retour (moodit::Ref,
    moodit::Tab), hiérarchie reproduite telle quelle (accès, bases virtuelles, `using`)."""

    def test_scalar_targets(self):
        self.assertEqual(("ref", "int"), supervisor.cpp_scalar_target(["ref", "int"]))
        self.assertEqual(("ref", "string"), supervisor.cpp_scalar_target(["ref", "string"]))
        self.assertEqual(("ptr", "double"), supervisor.cpp_scalar_target(["ptr", "double"]))
        self.assertEqual(("cptr", "int"), supervisor.cpp_scalar_target(["cptr", "int"]))
        self.assertIsNone(supervisor.cpp_scalar_target(["ptr", "string"]))
        self.assertIsNone(supervisor.cpp_scalar_target("int"))
        self.assertIsNone(supervisor.cpp_scalar_target(["ref", ["t", "c:@S@Rect", []]]))

    def test_std_usings_are_scoped_to_the_harness_body(self):
        inv = json.loads(json.dumps(CPP_INV))
        inv["usings"] = [["namespace", ["std"]], ["decl", ["std", "vector"]], ["namespace", ["autre"]]]
        model = cpp_model(inv)
        self.assertEqual([], model.usings)
        self.assertEqual("using namespace std;\nusing ::std::vector;\nusing ::Rect;\nusing ::f;\n",
                         supervisor.cpp_harness_usings(model, "string s; return f(1.0) > 0 && Rect(2).aire(1);"))
        self.assertEqual("", supervisor.cpp_harness_usings(cpp_model(), "return f(1.0) > 0;"))
        grader = supervisor.cpp_grader_source(model, "return f(1.0) > 0;", "N")
        self.assertIn("static int moodit_harnais(void) {\nusing namespace std;\n", grader)
        self.assertEqual(1, grader.count("using namespace std;"))

    def test_aggregate_fields(self):
        self.assertTrue(supervisor.cpp_aggregate_field_ok("int"))
        self.assertFalse(supervisor.cpp_aggregate_field_ok("void"))
        self.assertTrue(supervisor.cpp_aggregate_field_ok(["cstr"]))
        self.assertFalse(supervisor.cpp_aggregate_field_ok(["ptr", "int"]))

    def test_stub_parameters_capture_and_write_back(self):
        model = cpp_model()
        params = [[["ptr", "int"], False], [["cptr", "int"], False], [["ref", "int"], False],
                  ["int", False]]
        decl = supervisor.cpp_params_decl(model, params, 4, [])
        self.assertEqual("::moodit::Tab<int> a0, ::moodit::Tab<const int> a1, int & a2, int a3",
                         decl.replace("int &a2", "int & a2"))
        self.assertEqual(", a0, a1, ::moodit::Ref<int>{&a2}, a3",
                         supervisor.cpp_args_list(model, params, 4, []))
        self.assertEqual('moodit_printf("\\n%s|wb|1|%ld|%lld\\n", moodit_id, i, (long long) (v));',
                         supervisor.CppServer.wb_printf("int", 1, "i", "v"))
        self.assertIn("%La", supervisor.CppServer.wb_printf("double", 0, "0L", "v"))
        self.assertIn("%llu", supervisor.CppServer.wb_printf("unsigned int", 0, "0L", "v"))

    def test_inexact_relays_are_cross_checked_only_when_named(self):
        inv = json.loads(json.dumps(CPP_INV))
        inv["functions"].append({"name": "sortie", "ret": "void", "params": [[["ptr", "double"], False]],
                                 "tparams": [], "variadic": False, "ns": [], "defined": True})
        inv["functions"].append({"name": "max_ref", "ret": ["ref", "int"],
                                 "params": [[["ref", "int"], False]], "tparams": [],
                                 "variadic": False, "ns": [], "defined": True})
        inv["top_names"] += ["sortie", "max_ref"]
        model = cpp_model(inv)
        self.assertEqual(["max_ref", "sortie"],
                         supervisor.cpp_inexact_relays(model, "double d; sortie(&d); return max_ref(x) > 0;"))
        self.assertEqual([], supervisor.cpp_inexact_relays(model, "return f(1.0) == 1.0;"))
        self.assertIn("cpp_inexact_relays(model, harness)", runner_source(supervisor.run_c_rpc))

    @unittest.skipUnless(shutil.which("g++") and subprocess.run(
        [sys.executable, "-c", "import clang.cindex"], capture_output=True).returncode == 0,
        "g++ ou libclang absent (image C seulement) : couple C++ non exécuté")
    def test_real_pair_writes_back_and_mirrors_the_hierarchy(self):
        work = tempfile.mkdtemp()
        try:
            src = os.path.join(work, "solution.cpp")
            with open(src, "w", encoding="utf-8") as f:
                f.write(CPP_RELAY_SRC)
            inv = subprocess.run([sys.executable, "-I", supervisor.CPP_API, "--api", src, "cpp"],
                                 capture_output=True, text=True, timeout=120)
            self.assertEqual(0, inv.returncode, inv.stderr[-800:])
            model = supervisor.CppModel(json.loads(inv.stdout))
            for harness, expected in ((CPP_RELAY_HARNESS, 0), ("int a = 1, b = 2;\necharge(a, b);\n"
                                                                 "return a == 1;", None),
                                      ("int a = 1, b = 2;\nechange(a, b);\nreturn a == 1;", 1)):
                with self.subTest(harness=harness[:30]):
                    grader = os.path.join(work, "noteur.cpp")
                    server = os.path.join(work, "serveur.cpp")
                    with open(grader, "w", encoding="utf-8") as f:
                        f.write(supervisor.cpp_grader_source(model, harness, "NONCE42"))
                    with open(server, "w", encoding="utf-8") as f:
                        f.write(supervisor.cpp_server_source(model, CPP_RELAY_SRC))
                    built = [subprocess.run(["g++", "-std=c++20", "-O0", name, "-o", name[:-4]],
                                            capture_output=True, text=True, timeout=300)
                             for name in (grader, server)]
                    if expected is None:
                        # Nom inconnu du code soumis : le noteur ne compile pas (à revoir).
                        self.assertNotEqual(0, built[0].returncode)
                        continue
                    for b in built:
                        self.assertEqual(0, b.returncode, b.stderr[-1500:])
                    code, err = go_pump(grader[:-4], server[:-4])
                    self.assertEqual(expected, code, err[-1500:])
                    self.assertEqual(expected == 0, "NONCE42" in err, err[-500:])
        finally:
            shutil.rmtree(work, ignore_errors=True)

    @unittest.skipUnless(shutil.which("g++") and subprocess.run(
        [sys.executable, "-c", "import clang.cindex"], capture_output=True).returncode == 0,
        "g++ ou libclang absent (image C seulement) : inventaire clang non exécuté")
    def test_real_inventory_reads_template_defaults(self):
        """Défauts de template lus par clang : imbriqué (`A<int>>`, un seul jeton `>>`), mots
        multiples (`signed long int`), négatif, parenthésé, hexadécimal, octal, caractère,
        booléen, `std::string` ; `- -1` n'en donne aucun SANS faire planter l'inventaire."""
        src = "\n".join([
            "#include <string>",
            "template <class T> struct A { T v{}; };",
            "template <class U = A<int>> struct B1 { int k() const { return 1; } };",
            "template <class T = signed long int> struct B2 { int k() const { return 1; } };",
            "template <int N = -1> struct B3 { int k() const { return N; } };",
            "template <int N = (2)> struct B4 { int k() const { return N; } };",
            "template <int N = 0x10> struct B5 { int k() const { return N; } };",
            "template <int N = 010> struct B6 { int k() const { return N; } };",
            "template <char C = 'a'> struct B7 { int k() const { return C; } };",
            "template <bool F = true> struct B8 { int k() const { return F; } };",
            "template <class T = std::string> struct B9 { int k() const { return 1; } };",
            "template <int N = - -1> struct B10 { int k() const { return N; } };",
            "int main() { return 0; }", ""])
        work = tempfile.mkdtemp()
        try:
            path = os.path.join(work, "solution.cpp")
            with open(path, "w", encoding="utf-8") as f:
                f.write(src)
            inv = subprocess.run([sys.executable, "-I", supervisor.CPP_API, "--api", path, "cpp"],
                                 capture_output=True, text=True, timeout=120)
            self.assertEqual(0, inv.returncode, inv.stderr[-800:])
            types = {t["name"]: t for t in json.loads(inv.stdout)["types"]}
            defaults = {n: types[n]["tparams"][0][3] for n in types if n.startswith("B")}
            self.assertEqual("t", defaults["B1"][0])              # A<int>, par son USR
            self.assertTrue(defaults["B1"][1].endswith("@A"), defaults["B1"])
            self.assertEqual("long", defaults["B2"])
            self.assertEqual(["v", -1], defaults["B3"])
            self.assertEqual(["v", 2], defaults["B4"])
            self.assertEqual(["v", 16], defaults["B5"])
            self.assertEqual(["v", 8], defaults["B6"])
            self.assertEqual(["v", 97], defaults["B7"])
            self.assertEqual(["v", 1], defaults["B8"])
            self.assertEqual("string", defaults["B9"])
            self.assertIsNone(defaults["B10"])
        finally:
            shutil.rmtree(work, ignore_errors=True)

    @unittest.skipUnless(shutil.which("g++") and subprocess.run(
        [sys.executable, "-c", "import clang.cindex"], capture_output=True).returncode == 0,
        "g++ ou libclang absent (image C seulement) : inventaire clang non exécuté")
    def test_real_inventory_resolves_dependent_names_by_scope(self):
        """clang écrit un type dépendant sans qualificatif (`Boite<T>` dans `namespace a`) :
        relu de la portée la plus proche à la plus lointaine. `Noeud` dans `Liste` est
        `Liste::Noeud`, pas le `Noeud` global ; le défaut `class T = X` de `a` est `a::X`."""
        src = "\n".join([
            "namespace a {",
            "struct X { int v = 1; };",
            "template <class T> struct Boite { T v{}; Boite<T> copie() const { return *this; } };",
            "template <class T = X> struct B { T x; };",
            "}",
            "template <class A, class C> struct Paire { A a; C c; };",
            "struct Noeud { int v = 1; };",
            "struct Liste { struct Noeud { int w = 2; }; template <class T> struct L {",
            "    Paire<Noeud, T> p; }; };",
            "int main() { return 0; }", ""])
        work = tempfile.mkdtemp()
        try:
            path = os.path.join(work, "solution.cpp")
            with open(path, "w", encoding="utf-8") as f:
                f.write(src)
            inv = subprocess.run([sys.executable, "-I", supervisor.CPP_API, "--api", path, "cpp"],
                                 capture_output=True, text=True, timeout=120)
            self.assertEqual(0, inv.returncode, inv.stderr[-800:])
            types = json.loads(inv.stdout)["types"]
            usr = {(tuple(t["ns"]), t["name"], t["outer"] is not None): t["usr"] for t in types}
            by = {t["usr"]: t for t in types}
            boite = by[usr[(("a",), "Boite", False)]]
            copie = [m for m in boite["methods"] if m["name"] == "copie"]
            self.assertEqual(1, len(copie), boite["methods"])
            self.assertEqual(["t", boite["usr"], [["tp", 0, 0]]], copie[0]["ret"])
            b = by[usr[(("a",), "B", False)]]
            self.assertEqual(["t", usr[(("a",), "X", False)], []], b["tparams"][0][3])
            inner = usr[((), "Noeud", True)]
            l_type = [t for t in types if t["name"] == "L"][0]
            field = [f for f in l_type["fields"] if f["name"] == "p"][0]
            self.assertEqual(inner, field["type"][2][0][1], field)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def test_unsigned_value_parameter_is_named_like_python(self):
        """`unsigned long long N = 0xFFFFFFFFFFFFFFFF` : le noteur et le serveur nomment
        l'instanciation par sa valeur (18446744073709551615), pas -1 (cpp_wire_name)."""
        self.assertIn("if constexpr (decltype(V)(-1) > decltype(V)(0)) return "
                      "std::to_string((unsigned long long) V);", supervisor.CPP_GRADER_RUNTIME)

    @unittest.skipUnless(shutil.which("g++") and subprocess.run(
        [sys.executable, "-c", "import clang.cindex"], capture_output=True).returncode == 0,
        "g++ ou libclang absent (image C seulement) : couple C++ non exécuté")
    def test_real_pair_const_object_fields_and_enum_rvalue_refs(self):
        """Champ objet `const P` / `const P &` : le serveur compile (const_cast de la poignée) et
        le harnais lit le sous-objet ; paramètre `Couleur &&` relayé (prvalue)."""
        src = "\n".join([
            "struct P { int v; P(int x) : v(x) {} int get() const { return v; } };",
            "struct S { const P p; S() : p(3) {} };",
            "struct R { const P &p; R(const P &q) : p(q) {} };",
            "enum Couleur { Rouge, Vert };",
            "int f(Couleur &&c) { return c == Vert; }",
            "int main() { return 0; }", ""])
        harness = "S s;\nP q(4);\nR r(q);\nreturn s.p.get() == 3 && r.p.get() == 4 && f(Vert) == 1;"
        work = tempfile.mkdtemp()
        try:
            path = os.path.join(work, "solution.cpp")
            with open(path, "w", encoding="utf-8") as f:
                f.write(src)
            inv = subprocess.run([sys.executable, "-I", supervisor.CPP_API, "--api", path, "cpp"],
                                 capture_output=True, text=True, timeout=120)
            self.assertEqual(0, inv.returncode, inv.stderr[-800:])
            model = supervisor.CppModel(json.loads(inv.stdout))
            grader = os.path.join(work, "noteur.cpp")
            server = os.path.join(work, "serveur.cpp")
            with open(grader, "w", encoding="utf-8") as f:
                f.write(supervisor.cpp_grader_source(model, harness, "NONCE42"))
            with open(server, "w", encoding="utf-8") as f:
                f.write(supervisor.cpp_server_source(model, src))
            for name in (grader, server):
                b = subprocess.run(["g++", "-std=c++20", "-O0", name, "-o", name[:-4]],
                                   capture_output=True, text=True, timeout=300)
                self.assertEqual(0, b.returncode, b.stderr[-1500:])
            code, err = go_pump(grader[:-4], server[:-4])
            self.assertEqual(0, code, err[-1500:])
            self.assertIn("NONCE42", err)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def test_value_arguments_are_normalized_by_their_parameter_type(self):
        """libclang rend un `unsigned` en signé replié ; un défaut `unsigned N = -1` vaut
        4294967295 ; un `signed char` 253 vaut -3 ; un `bool` 5 vaut 1 — le nom au fil et
        l'argument écrit au serveur sont ceux du compilateur."""
        self.assertEqual(4000000000, supervisor.cpp_norm_value("unsigned int", -294967296))
        self.assertEqual(4294967295, supervisor.cpp_norm_value("unsigned int", -1))
        self.assertEqual(18446744073709551615, supervisor.cpp_norm_value("unsigned long long", -1))
        self.assertEqual(-3, supervisor.cpp_norm_value("signed char", 253))
        self.assertEqual(1, supervisor.cpp_norm_value("bool", 5))
        self.assertEqual(7, supervisor.cpp_norm_value("int", 7))
        self.assertEqual([["v", 4294967295], "int"], supervisor.cpp_norm_args(
            [["value", "N", "unsigned int"], ["type", "T"]], [["v", -1], "int"]))

    def test_bool_and_char_template_arguments_are_read_by_value(self):
        """`K<true>`, `K<'a'>`, `K<'\\xfd'>`, `K<'\\n'>` : lus par leur valeur (avant, un
        apostrophe rendait l'écriture illisible et le cas partait en relecture)."""
        class Bare:
            types = {}
        parse = supervisor.cpp_parse_spelling
        self.assertEqual(["v", 1], parse(Bare, "true"))
        self.assertEqual(["v", 0], parse(Bare, "false"))
        self.assertEqual(["v", 97], parse(Bare, "'a'"))
        self.assertEqual(["v", 253], parse(Bare, "'\\xfd'"))
        self.assertEqual(["v", 10], parse(Bare, "'\\n'"))
        self.assertEqual(["v", 8], parse(Bare, "'\\010'"))
        self.assertIsNone(parse(Bare, "'ab'"))

    def test_plain_hierarchy_is_detected_through_ancestors(self):
        """Dérivée sans virtuel dans sa lignée : contre-vérifiée (bouchons toujours polymorphes).
        Une base polymorphe, même lointaine, ou une exception standard suffit."""
        def ty(usr, bases, poly=False, std=None):
            return {"usr": usr, "polymorphic": poly, "virtual_dtor": poly, "stdbase": std,
                    "bases_all": [[["t", b], "public", False] for b in bases]}
        class M:
            pass
        cases = (({"B": ty("B", []), "D": ty("D", ["B"])}, True),
                 ({"B": ty("B", [], True), "D": ty("D", ["B"])}, False),
                 ({"A": ty("A", [], True), "B": ty("B", ["A"]), "D": ty("D", ["B"])}, False),
                 ({"E": ty("E", [], std="runtime_error"), "D": ty("D", ["E"])}, False),
                 ({"P": ty("P", [])}, False),
                 # Base polymorphe SANS destructeur virtuel (`virtual int f()`, `~B() {}`).
                 ({"B": dict(ty("B", [], True), virtual_dtor=False), "D": ty("D", ["B"])}, True))
        for types, expected in cases:
            m = M()
            m.types = types
            with self.subTest(types=sorted(types)):
                self.assertEqual(expected, supervisor.cpp_plain_hierarchy(m))

    def test_name_both_in_and_out_of_an_anonymous_namespace_is_dropped(self):
        """`int f(int)` et `namespace { int f(double); }` : le serveur appelle `::f(…)` qualifié,
        qui n'entre pas dans l'anonyme quand `::f` existe — `f(3.0)` partait vers `f(int)` et un
        code faux réussissait. Le nom est écarté (relecture) ; un nom seul dans l'anonyme reste."""
        def fn(name, ptype, anon):
            f = {"name": name, "ns": [], "ret": "int", "params": [[ptype, False]], "tparams": [],
                 "variadic": False, "defined": True}
            if anon:
                f["anon"] = True
            return f
        model = supervisor.CppModel({"functions": [
            fn("f", "int", False), fn("f", "double", True), fn("g", "int", True)]})
        self.assertEqual(["g"], sorted({f["name"] for f in model.functions}))

    def test_wire_name_fills_nested_defaults_with_five_element_tparams(self):
        """tparams à 5 éléments (`written` en dernier) : le défaut omis d'un argument IMBRIQUÉ est
        lu à l'index 3 — avant, `[-1]` rendait un booléen (TypeError, erreur interne)."""
        model = supervisor.CppModel({"types": [
            {"usr": "P", "name": "Pile", "ns": [], "kind": "struct", "methods": [], "fields": [],
             "ctors": [], "bases": [],
             "tparams": [["type", "T", None, None, False], ["value", "N", "int", ["v", 4], True]]},
            {"usr": "B", "name": "Boite", "ns": [], "kind": "struct", "methods": [], "fields": [],
             "ctors": [], "bases": [], "tparams": [["type", "T", None, None, False]]}]})
        self.assertEqual("Boite<Pile<int,4>>",
                         supervisor.cpp_wire_name(model, ["t", "B", [["t", "P", ["int"]]]]))

    def test_member_template_instantiations_and_generic_relays(self):
        """Méthode template d'une classe non template : au noteur, une définition GÉNÉRALE qui
        nomme ses arguments à l'instanciation (le noteur compile toujours) ; au serveur, une
        entrée par instanciation découverte qui convient à la surcharge (nature des arguments,
        pas de pointeur vers un scalaire par substitution), les défauts recopiés validés."""
        inv = json.loads(json.dumps(CPP_INV))
        rect = next(t for t in inv["types"] if t["name"] == "Rect")
        rect["methods"].append({"name": "fois", "ret": "int", "params": [["int", False]],
                                "tparams": [["value", "N", "unsigned int"]], "static": False,
                                "const": True, "virtual": False, "conversion": False,
                                "explicit": False, "variadic": False})
        rect["methods"].append({"name": "id", "ret": ["tp", 0, 0], "params": [[["tp", 0, 0], False]],
                                "tparams": [["type", "U", None, "int"]], "static": True,
                                "const": False, "virtual": False, "conversion": False,
                                "explicit": False, "variadic": False})
        rect["methods"].append({"name": "fois", "ret": "int", "params": [[["ptr", ["tp", 0, 0]], False]],
                                "tparams": [["type", "T"]], "static": False,
                                "const": True, "virtual": False, "conversion": False,
                                "explicit": False, "variadic": False})
        model = cpp_model(inv)
        found = {"errors": [], "types": [], "funcs": [["Rect::fois", 1, ["-1"]],
                                                       ["Rect::fois", 1, ["int"]],
                                                       ["Rect::id", 1, ["double"]]]}
        insts, finsts = supervisor.cpp_instantiations(model, found)
        usr = rect["usr"]
        fois = next(m for m in model.types[usr]["methods"] if m["name"] == "fois")
        ident = next(m for m in model.types[usr]["methods"] if m["name"] == "id")
        fois_ptr = [m for m in model.types[usr]["methods"] if m["name"] == "fois"][1]
        # Valeur pour `unsigned N`, normalisée ; `int` ne va pas à `unsigned N`, et `T *` avec
        # `T = int` n'est pas servi ; `-1` ne va pas à `class T`.
        self.assertEqual(sorted([((usr, fois["id"]), [["v", 4294967295]]),
                                 ((usr, ident["id"]), ["double"])]), sorted(finsts))
        self.assertNotIn(fois_ptr["id"], [k[1] for k, _a in finsts])
        grader = supervisor.cpp_grader_source(model, "return true;", "N", insts)
        self.assertIn("template <unsigned int N> int fois(int a0) const;", grader)
        # Paramètre de TYPE : jamais déduit à un champ de bouchon (déballé par le relais de
        # transfert, un par nom, staticité et constance).
        self.assertIn("template <class U = int> requires (!::moodit::est_champ_v<U>) static U id(U a0);",
                      grader)
        self.assertIn("template <class... MooditA> requires (::moodit::champ_parmi<MooditA...>) "
                      "static decltype(auto) id(MooditA &&... a) { return id(", grader)
        self.assertEqual(1, grader.count("decltype(auto) id(MooditA"))
        # `fois` : une seule surcharge à paramètre de type (`T *`), un seul relais de transfert.
        self.assertEqual(1, grader.count("decltype(auto) fois(MooditA &&... a) const"))
        self.assertIn('template <unsigned int N> int Rect::fois(int a0) const { return '
                      '::moodit::appel<int>(std::string("call") + std::string("<") + '
                      '::moodit::nom_v<N>() + ">"', grader)
        self.assertIn('template <class U> requires (!::moodit::est_champ_v<U>) U Rect::id(U a0) { return ::moodit::appel<U>('
                      'std::string("scall") + std::string("<") + ::moodit::nom<U>() + ">"', grader)
        self.assertNotIn("template <> int Rect::", grader)
        self.assertNotIn("template <> double Rect::", grader)
        server = supervisor.cpp_server_source(model, "", insts, finsts)
        self.assertIn('moodit_egal(moodit_op, "call<4294967295>")', server)
        self.assertIn("static_cast<const moodit_K *>(moodit_s)->template fois<4294967295>(", server)
        self.assertIn("moodit_K::template id<double>(", server)

    @unittest.skipUnless(shutil.which("g++") and subprocess.run(
        [sys.executable, "-c", "import clang.cindex"], capture_output=True).returncode == 0,
        "g++ ou libclang absent (image C seulement) : couple C++ non exécuté")
    def test_lookup_forms_the_stubs_do_not_reproduce_are_reported(self):
        """Amie (ADL), `using` dans un espace nommé, surcharge non publique : l'inventaire les
        rapporte (lookup_risks) et run_c_rpc contre-vérifie alors les réussites — `f(p, 1)` liait
        une autre surcharge au noteur et un code faux réussissait."""
        work = tempfile.mkdtemp()
        try:
            cases = (
                ("struct B { virtual ~B() {} }; struct D : B { private: ~D() {} };\n", {"nonpublic": ["D"]}),
                ("struct P { int v = 1; friend int f(const P &p, int k) { return 0; } };\n"
                 "int f(const P &p, double k) { return p.v + 1; }\n", {"friend": True}),
                ("namespace b { int g(int) { return 0; } }\n"
                 "namespace a { int g(double) { return 2; } using b::g; }\n", {"ns_using": True}),
                ("struct C { int k(double) { return 1; } C(double) {} private: int k(int) { return 0; }"
                 " C(int) {} };\n", {"nonpublic": ["k", "C"]}),
                ("#include <string_view>\nstruct B { virtual ~B() {} int f(const char *) const { return 1; } };\n"
                 "struct D : B { int f(std::string_view) const { return 2; } };\n", {"dropped": ["f"]}),
                ("int f(int x) { return x; }\n", {}))
            for k, (src, expected) in enumerate(cases):
                with self.subTest(src=src[:40]):
                    path = os.path.join(work, "r%d.cpp" % k)
                    with open(path, "w", encoding="utf-8") as f:
                        f.write(src + "int main() { return 0; }\n")
                    inv = subprocess.run([sys.executable, "-I", supervisor.CPP_API, "--api", path,
                                          "cpp"], capture_output=True, text=True, timeout=120)
                    self.assertEqual(0, inv.returncode, inv.stderr[-800:])
                    risks = json.loads(inv.stdout)["lookup_risks"]
                    self.assertEqual(expected.get("friend", False), risks["friend"])
                    self.assertEqual(expected.get("ns_using", False), risks["ns_using"])
                    self.assertEqual(sorted(expected.get("nonpublic", [])), sorted(risks["nonpublic"]))
                    self.assertEqual(sorted(expected.get("dropped", [])), sorted(risks["dropped"]))
            # Objet passé PAR VALEUR : deux copies au noteur (bouchon puis serveur) — une copie
            # qui croise les champs se compensait. Relais inexact, réussites contre-vérifiées.
            path = os.path.join(work, "v.cpp")
            with open(path, "w", encoding="utf-8") as f:
                f.write("struct P { int x, y; P(int a, int b) : x(a), y(b) {}\n"
                        "  P(const P &o) : x(o.y), y(o.x) {} };\n"
                        "int premier(P p) { return p.x; }\nint lire(const P &p) { return p.x; }\n"
                        "bool operator==(P a, P b) { return a.x == b.x; }\n"
                        "int main() { return 0; }\n")
            inv = subprocess.run([sys.executable, "-I", supervisor.CPP_API, "--api", path, "cpp"],
                                 capture_output=True, text=True, timeout=120)
            self.assertEqual(0, inv.returncode, inv.stderr[-800:])
            model = supervisor.CppModel(json.loads(inv.stdout))
            self.assertEqual(["operator==", "premier"], supervisor.cpp_inexact_relays(
                model, "P a(1, 2); return premier(a) == 1 && lire(a) == 1;"))
            self.assertEqual(["operator=="], supervisor.cpp_inexact_relays(
                model, "P a(1, 2); return a == a;"))
            # Paire const / non const à retours différents, méthode ref-qualifiée : rapportées ;
            # appel qualifié `d.B::f()` et membre statique objet : repérés.
            path = os.path.join(work, "q.cpp")
            with open(path, "w", encoding="utf-8") as f:
                f.write("struct In { int x = 1; int get() { return x; } long get() const { return x; }\n"
                        "  int r() & { return 1; } int r() && { return 2; } };\n"
                        "struct Out { In in; static In shared; };\nIn Out::shared;\n"
                        "struct B { virtual ~B() {} virtual int f() const { return 7; } };\n"
                        "int main() { return 0; }\n")
            inv = subprocess.run([sys.executable, "-I", supervisor.CPP_API, "--api", path, "cpp"],
                                 capture_output=True, text=True, timeout=120)
            self.assertEqual(0, inv.returncode, inv.stderr[-800:])
            model = supervisor.CppModel(json.loads(inv.stdout))
            self.assertLessEqual({"get", "r"}, model.qual_pairs)
            # `int r() &` / `int r() &&` : une seule gardée (pas d'ambiguïté, le noteur compile).
            self.assertEqual([[0]], [m["ar"] for t in model.types.values() for m in t["methods"]
                                     if m["name"] == "r"])
            # `#include` réellement suivis seulement (clang, include_lines) : un `#ifdef _WIN32`
            # ou un `#if 0` n'entre pas au noteur.
            path = os.path.join(work, "i.cpp")
            with open(path, "w", encoding="utf-8") as f:
                f.write("#include <utility>\n#ifdef _WIN32\n#include <windows.h>\n#endif\n"
                        "#if 0\n#include <conio.h>\n#endif\nint f(int x) { return x; }\n"
                        "int main() { return 0; }\n")
            inv = subprocess.run([sys.executable, "-I", supervisor.CPP_API, "--api", path, "cpp"],
                                 capture_output=True, text=True, timeout=120)
            with open(path, encoding="utf-8") as f:
                text = f.read()
            self.assertEqual("#include <utility>\n", supervisor.student_std_includes(
                text, json.loads(inv.stdout)["include_lines"]))
            self.assertEqual(["B"], supervisor.cpp_qualified_calls(model, "B b; return b.B::f() == 7;"))
            self.assertEqual([], supervisor.cpp_qualified_calls(model, "B b; return b.f() == 7;"))
            self.assertEqual(["shared"], supervisor.cpp_harness_static_objects(
                model, "return Out::shared.get() == 1;"))
            self.assertEqual([], supervisor.cpp_harness_static_objects(model, "Out o; return o.in.get() == 1;"))
            # Membres spéciaux dont le bouchon n'a pas la forme (affectation par valeur ou
            # `void`, conversion non const, `P(P &)`) : marqués ; paire const / non const à
            # retours différents : deux bouchons, appel const par un pointeur const ; classe
            # soumise dérivée par le harnais : rapportée.
            specials = (("struct P { int x; P &operator=(P o) { x = o.x; return *this; } };", True),
                        ("struct P { int x; void operator=(const P &o) { x = o.x; } };", True),
                        ("struct P { int x; operator int() { return x; } };", True),
                        ("struct P { int x; P() : x(0) {} P(P &o) : x(o.x) {} };", True),
                        ("struct P { int x; P &operator=(const P &o) { x = o.x; return *this; }\n"
                         "  operator int() const { return x; } };", False))
            for k, (src, odd) in enumerate(specials):
                with self.subTest(special=src[:50]):
                    path = os.path.join(work, "s%d.cpp" % k)
                    with open(path, "w", encoding="utf-8") as f:
                        f.write(src + "\nint main() { return 0; }\n")
                    inv = subprocess.run([sys.executable, "-I", supervisor.CPP_API, "--api", path,
                                          "cpp"], capture_output=True, text=True, timeout=120)
                    self.assertEqual(0, inv.returncode, inv.stderr[-800:])
                    model = supervisor.CppModel(json.loads(inv.stdout))
                    self.assertEqual(odd, any(t.get("odd_special") for t in model.types.values()))
            path = os.path.join(work, "c.cpp")
            with open(path, "w", encoding="utf-8") as f:
                f.write("struct V { int t[2] = {0, 0}; int &operator[](int i) { return t[i]; }\n"
                        "  int operator[](int i) const { return t[i]; } };\n"
                        "struct B { virtual ~B() {} virtual int f() const { return 1; } };\n"
                        "int main() { return 0; }\n")
            inv = subprocess.run([sys.executable, "-I", supervisor.CPP_API, "--api", path, "cpp"],
                                 capture_output=True, text=True, timeout=120)
            model = supervisor.CppModel(json.loads(inv.stdout))
            pair = [m for t in model.types.values() for m in t["methods"] if m["name"] == "operator[]"]
            self.assertEqual([[1], [1]], [m["ar"] for m in pair])
            server = supervisor.cpp_server_source(model, "", (), ())
            self.assertIn("static_cast<const moodit_K *>(moodit_s)->operator[](", server)
            self.assertEqual(["B"], supervisor.cpp_harness_derived(
                model, "struct D : public B { int f() const override { return 2; } }; return true;"))
            self.assertEqual([], supervisor.cpp_harness_derived(
                model, "struct W { int k; }; B b; return b.f() == 1; // struct X : B {"))
        finally:
            shutil.rmtree(work, ignore_errors=True)
        source = runner_source(supervisor.run_c_rpc)
        self.assertIn('if (risks.get("friend") is True or risks.get("ns_using") is True or model.usings',
                      source)
        # Alias de références scalaires, référence const rendue, écriture avant un `throw`
        # attrapé : relais inexacts (contre-vérifiés).
        def fn(name, params, ret="void"):
            return {"name": name, "ret": ret, "params": [[p, False] for p in params], "tparams": [],
                    "variadic": False, "ns": [], "defined": True}
        model = supervisor.CppModel({"functions": [
            fn("echange", [["ref", "int"], ["ref", "int"]]),
            fn("nom", [], ["cref", "string"]),
            fn("divise", ["int", "int", ["ref", "int"]]),
            fn("simple", [["ref", "int"]])]})
        self.assertEqual(["echange"], supervisor.cpp_inexact_relays(model, "int x = 1; echange(x, x);"))
        self.assertEqual(["nom"], supervisor.cpp_inexact_relays(model, "return nom() == \"A\";"))
        self.assertEqual([], supervisor.cpp_inexact_relays(model, "int q; divise(1, 0, q); simple(q);"))
        self.assertEqual(["divise", "simple"], supervisor.cpp_inexact_relays(
            model, "int q; try { divise(1, 0, q); simple(q); } catch (int) {}"))
        for needle in ('or any(harness_mentions(harness, n) for n in CPP_SEMANTIC_TRIGGERS)',
                       'risks.get("nonpublic") or (), risks.get("dropped") or ()',
                       'or any(n.startswith("operator") or harness_mentions(harness, n) for n in nonpublic)',
                       'for n in sorted(model.qual_pairs))', 'or cpp_plain_hierarchy(model)'):
            self.assertIn(needle, source)

    def test_const_and_reference_qualified_pairs_are_reported(self):
        """`int v() const` / `int v()` fusionnées, `f(int &)` / `f(const int &)` : le serveur
        relit en non const, le vrai C++ prend la const — noms rapportés (contre-vérifiés)."""
        def m(name, params, const=False):
            return {"name": name, "ret": "int", "params": params, "tparams": [], "variadic": False,
                    "static": False, "const": const, "virtual": False}
        model = supervisor.CppModel({
            "types": [{"usr": "P", "name": "P", "ns": [], "kind": "struct", "tparams": [],
                       "fields": [], "ctors": [], "bases": [],
                       "methods": [m("v", [], True), m("v", []), m("w", [])]}],
            "functions": [
                {"name": "f", "ret": "int", "params": [[["ref", "int"], False]], "tparams": [],
                 "variadic": False, "ns": [], "defined": True},
                {"name": "f", "ret": "int", "params": [[["cref", "int"], False]], "tparams": [],
                 "variadic": False, "ns": [], "defined": True},
                {"name": "g", "ret": "int", "params": [[["cref", "int"], False]], "tparams": [],
                 "variadic": False, "ns": [], "defined": True}]})
        self.assertEqual({"f", "v"}, model.qual_pairs)

    @unittest.skipUnless(shutil.which("g++") and subprocess.run(
        [sys.executable, "-c", "import clang.cindex"], capture_output=True).returncode == 0,
        "g++ ou libclang absent (image C seulement) : couple C++ non exécuté")
    def test_real_pairs_scopes_values_and_member_templates(self):
        """Bout en bout (inventaire, découverte, noteur, serveur) : `::N` et `::Boite` masqués
        par un homonyme d'espace de noms (argument, tête, défaut), classe imbriquée contre
        globale, valeurs non signées / bool / char, méthodes templates (déduites, valeur,
        explicites, statique, espace de noms, surcharges de même nom, `T *` à côté de `T`,
        défaut, référence universelle) ; un code faux échoue ; un appel que la découverte ne
        voit pas fait échouer le couple, le noteur compilant toujours."""
        pre = ("template <class A, class C> struct Paire { A a; C c; };\n"
               "struct N { int v = 1; int g() const { return 10; } };\n"
               "namespace x { struct N { int v = 2; int g() const { return 20; } };\n")
        boite = ("template <class A> struct Boite { A a{}; int g() const { return 1; } };\n"
                 "namespace a { template <class A> struct Boite { A a{}; int g() const { return 2; } };\n")
        cases = [
            ("arg_global", pre + "template <class T> struct E { Paire<::N, T> r; int f() const "
             "{ return r.a.g(); } }; }\n", "x::E<int> e; return e.f() == 10 && e.r.a.g() == 10;", 0),
            ("arg_global_wrong", pre + "template <class T> struct E { Paire<::N, T> r; int f() "
             "const { return r.a.g(); } }; }\n", "x::E<int> e; return e.r.a.g() == 20;", 1),
            ("head_global", boite + "template <class T> struct G { ::Boite<T> b; int f() const "
             "{ return b.g(); } }; }\n", "a::G<int> e; return e.f() == 1 && e.b.g() == 1;", 0),
            ("default_global", "struct X { int g() const { return 1; } };\nnamespace a { struct X "
             "{ int g() const { return 2; } };\ntemplate <class T = ::X> struct G { T x; int f() "
             "const { return x.g(); } }; }\n", "a::G<> e; return e.f() == 1 && e.x.g() == 1;", 0),
            ("nested_vs_global", "template <class A, class C> struct Paire { A a; C c; };\n"
             "struct Noeud { int g() const { return 1; } };\nstruct Liste { struct Noeud { int g() "
             "const { return 2; } };\n  template <class T> static int f(Paire<::Noeud, T> p) "
             "{ return p.a.g(); } };\n", "Paire<Noeud, int> p; return Liste::f(p) == 1;", 0),
            ("uint_default", "template <unsigned int N = -1> struct B { unsigned n() const "
             "{ return N; } };\n", "B<> b; return b.n() == 4294967295u;", 0),
            ("ull_default", "template <unsigned long long N = 0xFFFFFFFFFFFFFFFF> struct B { int "
             "n() const { return N == 0xFFFFFFFFFFFFFFFFull; } };\n", "B<> b; return b.n() == 1;", 0),
            ("uint_explicit", "template <unsigned int N> struct B { unsigned n() const { return N; "
             "} };\n", "B<4000000000u> b; return b.n() == 4000000000u;", 0),
            ("bool_char", "template <bool B> struct K { int n() const { return B ? 1 : 2; } };\n"
             "template <signed char C> struct S { int n() const { return C; } };\n",
             "K<true> k; S<-3> s; return k.n() == 1 && s.n() == -3;", 0),
            ("member_templates", "namespace a { struct P { int v; P(int x) : v(x) {} int get() const "
             "{ return v; } }; struct L { template <class T> static T deux(T x) { return x + x; }\n"
             "  template <class T> T id(T x) const { return x; }\n"
             "  template <class T> int lit(const T &x) const { return x.get(); }\n"
             "  template <unsigned N> unsigned fois(unsigned x) const { return N * x; }\n"
             "  template <bool B, char C> int bc() const { return B + C; } }; }\n",
             "a::L l; a::P p(4); return a::L::deux(4) == 8 && l.id(2.5) == 2.5 && l.id<long>(7) == 7"
             " && l.lit(p) == 4 && l.fois<3>(2) == 6 && l.bc<true, 'a'>() == 98;", 0),
            ("member_template_wrong", "struct L { template <class T> static int f(T x) { return 0; "
             "} };\n", "return L::f(3) == 1;", 1),
            # Non découvert (adresse de spécialisation, lambda générique) : le noteur compile,
            # le serveur n'a pas d'aiguillage (sortie 3, « appel sans aiguillage »), échec du couple — que le
            # chemin direct contre-vérifie (relecture pour une réponse juste, cross_check).
            ("member_template_undiscovered", "struct L { template <class T> static int f(T x) "
             "{ return 1; } };\n", "auto p = &L::f<int>; return p(3) == 1;", 3),
            ("member_template_lambda", "struct L { template <class T> int g(T x) const { return 2; "
             "} };\n", "L l; auto h = [&](auto v) { return l.g(v); }; return h(3) == 2;", 3),
            # Surcharges de même nom : chaque instanciation va à la surcharge qui lui convient.
            ("member_template_overloads", "struct C { template <class T> int f(T) const { return 1; }"
             "\n  template <int N> int f() const { return N; } };\n",
             "C c; return c.f<int>(3) == 1 && c.f<5>() == 5 && c.f(2.5) == 1;", 0),
            ("member_template_pointer", "struct C { template <class T> int f(T *p) const { return *p; "
             "}\n  template <class T> int f(T x) const { return 7; } };\n",
             "C c; double d = 1; return c.f(d) == 7;", 0),
            ("member_template_default", "struct C { template <class T = int> T zero() const "
             "{ return T(4); } };\n", "C c; return c.zero() == 4 && c.zero<double>() == 4.0;", 0),
            ("member_template_forward", "struct C { template <class T> int add(T &&x) const "
             "{ return 1; } };\n", "C c; return c.add(3) == 1;", 0),
            # Énuméré, `enum class`, `T &` sur un scalaire (écriture rendue), champ de bouchon,
            # chaîne C (non servie : refusée, le noteur compile).
            ("member_template_enum", "enum E { A, B }; enum class F { X, Y };\nstruct C { template "
             "<class T> int g(T x) const { return (int) x; } };\n",
             "C c; return c.g(B) == 1 && c.g(F::Y) == 1;", 0),
            ("member_template_ref_scalar", "struct C { template <class T> void inc(T &x) const "
             "{ x += 1; } };\n", "C c; int a = 1; double d = 2; c.inc(a); c.inc(d); "
             "return a == 2 && d == 3;", 0),
            ("member_template_field_and_cstr", "struct P { int v = 4; };\nstruct C { template "
             "<class T> int g(const T &x) const { return 1; } };\n",
             "C c; P p; return c.g(p.v) == 1 && c.g(\"x\") == 1;", 3),
            # Champ de bouchon passé à un template soumis : déballé par le relais de transfert
            # (par valeur, `const T &`, retour `T`, statique, mêlé à un littéral) ; un `T &`
            # rend l'écriture au champ ; une référence vers un énuméré aussi.
            ("template_field_args", "struct P { int x = 4; int y = 7; int v = 1; };\n"
             "template <class T> T plus_grand(T a, T b) { return a > b ? a : b; }\n"
             "template <class T> T maxi(const T &a, const T &b) { return a > b ? a : b; }\n"
             "template <class T> void inc(T &x) { x += 1; }\n"
             "struct C { template <class T> int g(T x) const { return x; }\n"
             "  template <class T> static int s(T x) { return x + 1; }\n"
             "  template <class T> void dbl(T &x) { x *= 2; } };\n",
             "P p; C c; inc(p.v); c.dbl(p.y); return plus_grand(p.x, p.v) == 4 && maxi(p.x, 9) == 9"
             " && c.g(p.x) == 4 && C::s(p.x) == 5 && p.v == 2 && p.y == 14;", 0),
            ("template_field_ref_wrong", "struct P { int v = 1; };\n"
             "template <class T> void inc(T &x) { }\n", "P p; inc(p.v); return p.v == 2;", 1),
            ("enum_refs", "enum E { A, B };\nenum class K { X, Y };\nvoid f(E &x) { x = B; }\n"
             "struct C { void g(K &x) { x = K::Y; } template <class T> void h(T &x) const { x = B; } };\n",
             "E e = A; f(e); K k = K::X; C c; c.g(k); E e2 = A; c.h(e2); return e == B && k == K::Y"
             " && e2 == B;", 0),
            # `T &&` sur un champ : rien ne se déduit (jamais `f<int>(int &&)`, qui perdrait
            # l'écriture et ferait réussir ce code faux) — sans aiguillage, le chemin direct
            # tranche ; surcharges templates statique et non statique
            # (pas de relais de transfert) ; champ d'un objet const vers `T &` ; espace de noms
            # (qualifié, ADL) ; défaut de paramètre de type d'une fonction libre.
            ("template_rref_field_wrong", "struct P { int v = 1; };\n"
             "template <class T> void f(T &&x) { x = 2; }\n", "P p; f(p.v); return p.v == 1;", 3),
            ("template_forms_round9", "namespace a { struct P { int x = 4; };\n"
             "  template <class T> T id(T v) { return v; }\n"
             "  template <class T> int g(const P &, T v) { return v; } }\n"
             "struct Q { int v = 1; };\ntemplate <class T> int get(T &x) { return x; }\n"
             "template <class T, class U = int> T dft(T a) { return a + sizeof(U) - 4; }\n"
             "struct C { template <class T> int g(T) const { return 1; }\n"
             "  template <class T> static int g(T, T) { return 2; } };\n",
             "a::P p; const Q q; C c; int v = 4; return a::id(p.x) == 4 && g(p, p.x) == 4"
             " && get(q.v) == 1 && dft(v) == 4 && dft(p.x) == 4 && c.g(1) == 1 && C::g(1, 2) == 2;", 0),
            # Prototype puis définition (défaut écrit une fois, autres noms) ; espaces anonyme et
            # `inline` ; défaut NON représentable : opaque, le noteur compile et l'appel part sans
            # aiguillage (jamais servi avec la valeur opaque).
            ("template_forms_round10", "template <class T, class U = int> T id(T a);\n"
             "template <class T, class U> T id(T a) { return a; }\n"
             "template <class T> T id2(T);\ntemplate <class X> X id2(X u) { return u; }\n"
             "namespace { int f(int x) { return x + 1; } }\n"
             "namespace a { inline namespace v1 { int g(int x) { return x * 2; } struct P { int v = 3; }; } }\n",
             "a::P p; return id(4) == 4 && id2(5) == 5 && f(1) == 2 && a::g(2) == 4 && p.v == 3;", 0),
            ("template_opaque_default", "template <class T, int N = sizeof(T)> int taille(T) { return N; }\n",
             "return taille(1) == 4;", 3),
            # Défaut d'un template de classe omis par clang dans un argument IMBRIQUÉ
            # (`Boite<Pile<int>>`, `taille(Pile<int>)`) : cpp_wire_name lit l'index 3 (le défaut),
            # pas le 5e élément `written` (TypeError, erreur interne). `inline namespace` nommé
            # en entier ou non ; prototype dont seule la définition a le défaut opaque ; défaut
            # en tête d'une fonction ; argument explicite d'un type standard (sans aiguillage).
            ("template_forms_round11", "template <class T, int N = 4> struct Pile { int cap() const { return N; } };\n"
             "template <class T> struct Boite { T v; int k() const { return v.cap(); } };\n"
             "template <class T> int taille(const T &p) { return p.cap(); }\n"
             "namespace a { inline namespace v1 { int f(int x) { return x * 2; } } }\n",
             "Pile<int> p; Boite<Pile<int>> b; return taille(p) == 4 && b.k() == 4 && a::f(1) == 2"
             " && a::v1::f(2) == 4;", 0),
            ("template_opaque_second", "#include <functional>\ntemplate <class T, class C> bool lt(T, T);\n"
             "template <class T, class C = std::less<T>> bool lt(T a, T b) { return C()(a, b); }\n"
             "template <class C = std::less<int>, class T> bool lt2(T a, T b) { return C()(a, b); }\n",
             "return lt(1, 2) && lt2(1, 2) && lt2<std::less<int>>(1, 2);", 3),
            # Template d'un espace `inline` : clang l'écrit `a::B<int>`, instanciation servie.
            ("inline_ns_template", "namespace a { inline namespace v1 { template <class T> struct B {"
             " T v{}; T get() const { return v + 1; } }; struct P { int k = 4; }; } }\n"
             "template <class T> int get(const T &p) { return p.k; }\n",
             "a::B<int> b; a::P p; return b.get() == 1 && get(p) == 4;", 0),
            # Conversion vers la base : `moodit` n'est plus associé par ADL (base des bouchons
            # dans `moodit::base`), `moodit::code<D>` ne bat plus `code(const B &)`.
            # Et l'inverse : `code(const B &)` / `appel(const B &)` soumis ne sont plus choisis
            # par le runtime pour encoder un B (récursion, plantage).
            ("adl_runtime_names", "struct B { int v = 2; virtual ~B() {} }; struct D : B {};\n"
             "int code(const B &b) { return 3; } int deballe(const B &) { return 4; }\n"
             "int appel(const B &b) { return b.v; } struct H { int v = 7; int k(const B &b) const { return b.v; } };\n",
             "D d; B b; H h; return code(d) == 3 && deballe(d) == 4 && code(b) == 3 && appel(b) == 2"
             " && h.k(b) == 2;", 0),
            # Destructeur protégé d'une interface (`protected: ~Forme()`) : le serveur compile.
            ("protected_dtor", "struct Forme { virtual int aire() const = 0; protected: ~Forme() = default; };\n"
             "struct Carre final : Forme { int aire() const override { return 4; } };\n",
             "Carre k; return k.aire() == 4;", 0),
            # `reecrit(const B &, int)` soumis (récursion du noteur) ; `deballe(int)` appelé sur
            # un champ : l'aide du runtime (ADL par Champ) ne bat plus le bouchon soumis.
            ("adl_runtime_fields", "struct B { int v = 1; }; int lit(const B &b) { return b.v; }\n"
             "void reecrit(const B &, int) {} int deballe(int x) { return x + 1; }\n"
             "int par_ref(int x) { return x * 2; } struct P { int v = 3; };\n",
             "B b; P p; return lit(b) == 1 && deballe(p.v) == 4 && par_ref(p.v) == 6;", 0),
        ]
        work = tempfile.mkdtemp()
        try:
            for name, src, harness, expected in cases:
                with self.subTest(name=name):
                    src = src + "int main() { return 0; }\n"
                    path = os.path.join(work, name + ".cpp")
                    with open(path, "w", encoding="utf-8") as f:
                        f.write(src)
                    inv = subprocess.run([sys.executable, "-I", supervisor.CPP_API, "--api", path,
                                          "cpp"], capture_output=True, text=True, timeout=120)
                    self.assertEqual(0, inv.returncode, inv.stderr[-800:])
                    model = supervisor.CppModel(json.loads(inv.stdout))
                    stage1 = os.path.join(work, name + "_d.cpp")
                    with open(stage1, "w", encoding="utf-8") as f:
                        f.write(supervisor.cpp_grader_source(model, harness, "0"))
                    found = subprocess.run([sys.executable, "-I", supervisor.CPP_API, "--discover",
                                            stage1], capture_output=True, text=True, timeout=120)
                    self.assertEqual(0, found.returncode, found.stderr[-800:])
                    insts, finsts = supervisor.cpp_instantiations(model, json.loads(found.stdout))
                    grader = os.path.join(work, name + "_g.cpp")
                    server = os.path.join(work, name + "_s.cpp")
                    with open(grader, "w", encoding="utf-8") as f:
                        f.write(supervisor.cpp_grader_source(model, harness, "NONCE42", insts))
                    with open(server, "w", encoding="utf-8") as f:
                        f.write(supervisor.cpp_server_source(model, src, insts, finsts))
                    built = [subprocess.run(["g++", "-std=c++20", "-O0", p, "-o", p[:-4]],
                                            capture_output=True, text=True, timeout=300)
                             for p in (grader, server)]
                    self.assertEqual(0, built[1].returncode, built[1].stderr[-1500:])
                    if expected is None:
                        self.assertNotEqual(0, built[0].returncode)
                        continue
                    self.assertEqual(0, built[0].returncode, built[0].stderr[-1500:])
                    code, err = go_pump(grader[:-4], server[:-4])
                    self.assertEqual(expected, code, err[-1500:])
                    if expected == 3:
                        # Non servi : la plateforme, pas le code soumis (hors STUDENT_ENDED_MARKS).
                        self.assertIn("[MOODIT] appel sans aiguillage au serveur", err)
                        self.assertFalse(any(m in err for m in supervisor.STUDENT_ENDED_MARKS))
        finally:
            shutil.rmtree(work, ignore_errors=True)


class RequiredToolchainTest(unittest.TestCase):
    """Dans une image runner (CI : MOODIT_REQUIRE_TOOLCHAIN=c|go|csharp|java), la chaîne des couples
    RÉELS doit être là : sans elle, leurs tests seraient ignorés et le pas resterait vert."""

    def test_required_toolchain_is_present(self):
        lang = os.environ.get("MOODIT_REQUIRE_TOOLCHAIN", "")
        if not lang:
            self.skipTest("hors image runner : aucune chaîne exigée")
        if lang == "c":
            self.assertTrue(shutil.which("g++"), "g++ absent de l'image C")
            self.assertEqual(0, subprocess.run([sys.executable, "-c", "import clang.cindex"],
                                               capture_output=True).returncode, "libclang absent")
        elif lang == "go":
            self.assertTrue(shutil.which("go"), "go absent de l'image Go")
            self.assertTrue(os.path.exists(supervisor.GO_API), "go_api absent de l'image Go")
        elif lang == "csharp":
            self.assertTrue(shutil.which("mcs") and shutil.which("mono"), "mono absent de l'image C#")
        elif lang == "java":
            self.assertTrue(shutil.which("javac") and shutil.which("javap") and shutil.which("java"),
                            "javac, javap ou java absent de l'image Java")
        else:
            self.fail("MOODIT_REQUIRE_TOOLCHAIN inconnu : " + lang)


if __name__ == "__main__":
    unittest.main(verbosity=1)
