package com.moodit.core_service.service;

import com.moodit.core_service.dto.QuestionResultDTO;
import com.moodit.core_service.model.Question;
import com.moodit.core_service.model.TestCase;
import org.junit.jupiter.api.Test;

import java.util.List;
import java.util.Map;

import static org.assertj.core.api.Assertions.assertThat;

/**
 * Notation d'une question Code : score DÉCIMAL au dixième près = total × (poids réussis / poids
 * total). Vérifie l'arrondi, le crédit partiel pondéré, les bornes, et l'état « en cours ».
 */
class CodeGradingTest {

    private Question question(int id, double total) {
        Question q = new Question();
        q.setId(id);
        q.setTotalScore(total);
        return q;
    }

    private TestCase harness(int id, int weight) {
        TestCase t = new TestCase();
        t.setId(id);
        t.setName("h" + id);
        t.setWeight(weight);
        return t;
    }

    @Test
    void decimal_score_rounded_to_one_decimal() {
        // 2.5 pts, 2 harnais réussis sur 3 (poids égaux) → 2.5 × 2/3 = 1.666… → 1.7
        QuestionResultDTO r = CodeGrading.build(
                question(1, 2.5),
                List.of(harness(10, 1), harness(11, 1), harness(12, 1)),
                verdicts(10, true, 11, true, 12, false),
                "print(42)");
        assertThat(r.getEarned()).isEqualTo(1.7);
        assertThat(r.getMax()).isEqualTo(2.5);
        assertThat(r.getSubmittedCode()).isEqualTo("print(42)"); // code soumis conservé pour la révision
    }

    @Test
    void weighted_partial_credit() {
        // 5.0 pts, poids 3 réussi + poids 1 échoué → 5 × 3/4 = 3.75 → 3.8
        QuestionResultDTO r = CodeGrading.build(
                question(1, 5.0),
                List.of(harness(10, 3), harness(11, 1)),
                verdicts(10, true, 11, false),
                "code");
        assertThat(r.getEarned()).isEqualTo(3.8);
    }

    @Test
    void poids_nul_ou_negatif_compte_pour_un() {
        // Un poids 0 (ou négatif) saisi par erreur ne doit pas rendre un harnais « gratuit » :
        // il compte pour 1. 4 pts, harnais poids 0 échoué + poids 1 réussi → 4 × 1/2 = 2.0.
        TestCase zero = harness(10, 0);
        TestCase negatif = harness(12, -3);
        QuestionResultDTO r = CodeGrading.build(
                question(1, 4.0),
                List.of(zero, harness(11, 1)),
                verdicts(10, false, 11, true),
                "code");
        assertThat(r.getEarned()).isEqualTo(2.0);

        QuestionResultDTO neg = CodeGrading.build(
                question(1, 4.0), List.of(negatif, harness(11, 1)), verdicts(12, true, 11, false), "code");
        assertThat(neg.getEarned()).isEqualTo(2.0);
    }

    @Test
    void all_passed_earns_full_score() {
        QuestionResultDTO r = CodeGrading.build(
                question(1, 3.0),
                List.of(harness(10, 2), harness(11, 1)),
                verdicts(10, true, 11, true),
                "code");
        assertThat(r.getEarned()).isEqualTo(3.0);
    }

    @Test
    void none_passed_earns_zero() {
        QuestionResultDTO r = CodeGrading.build(
                question(1, 4.0),
                List.of(harness(10, 1), harness(11, 1)),
                verdicts(10, false, 11, false),
                "code");
        assertThat(r.getEarned()).isEqualTo(0.0);
    }

    @Test
    void empty_harnesses_is_pending() {
        QuestionResultDTO r = CodeGrading.build(question(1, 2.0), List.of(), Map.of(), "code");
        assertThat(r.getEarned()).isEqualTo(0.0);
        assertThat(r.getMax()).isEqualTo(2.0);
        assertThat(r.getTests()).isNull();   // correction async pas encore terminée
        assertThat(r.getSubmittedCode()).isEqualTo("code"); // code conservé même « en cours »
    }

    /** Carte id de cas → verdict, à partir de paires (id, réussi). */
    private static Map<Integer, CodeVerdict> verdicts(Object... idPassed) {
        Map<Integer, CodeVerdict> out = new java.util.HashMap<>();
        for (int i = 0; i < idPassed.length; i += 2) {
            out.put((Integer) idPassed[i], CodeVerdict.of((Boolean) idPassed[i + 1]));
        }
        return out;
    }

    @Test
    void failure_reason_reaches_the_student_result() {
        // #116 : la raison d'un échec (code fixe) et l'erreur de compilation du code seul vont
        // au résultat ; un cas réussi n'en a pas, un verdict antérieur à V10 non plus.
        QuestionResultDTO r = CodeGrading.build(
                question(1, 3.0),
                List.of(harness(10, 1), harness(11, 1), harness(12, 1)),
                Map.of(10, CodeVerdict.pass(),
                        11, new CodeVerdict(false, CodeVerdict.COMPILE_ERROR, "main.c:3: error"),
                        12, new CodeVerdict(false, null, null)),
                "code");
        assertThat(r.getTests()).containsExactly(
                new com.moodit.core_service.dto.CodingTestResultDTO("h10", true, 1, null, null),
                new com.moodit.core_service.dto.CodingTestResultDTO("h11", false, 1,
                        CodeVerdict.COMPILE_ERROR, "main.c:3: error"),
                new com.moodit.core_service.dto.CodingTestResultDTO("h12", false, 1, null, null));
    }

    @Test
    void verdict_keeps_only_safe_reasons() {
        // Défense en profondeur : raison inconnue → générique ; texte gardé seulement pour une
        // erreur de compilation ou un refus, et borné ; rien sur un cas réussi.
        assertThat(new CodeVerdict(false, "<script>", "x")).isEqualTo(CodeVerdict.fail(CodeVerdict.FAILED));
        assertThat(new CodeVerdict(false, CodeVerdict.TIME_LIMIT, "harnais : attendu 42").reasonDetail()).isNull();
        assertThat(new CodeVerdict(true, CodeVerdict.CRASH, "x")).isEqualTo(CodeVerdict.pass());
        assertThat(new CodeVerdict(false, CodeVerdict.REFUSED, "y".repeat(5000)).reasonDetail())
                .hasSize(CodeVerdict.MAX_DETAIL);
    }
}
