package com.moodit.core_service.exception;

/**
 * La publication d'un quiz exige que ses harnais compilent contre le code de départ (#116), et
 * ce n'est pas encore établi. Mappée en 503, rien n'est enregistré ; {@link #state()} dit
 * pourquoi (en-tête {@code X-Harness-Check}, message de l'éditeur).
 */
public class HarnessCheckUnavailableException extends RuntimeException {

    /** Pourquoi la vérification n'est pas tranchée. */
    public enum State {
        /** Impossible pour l'instant (service d'exécution injoignable, saturé). */
        UNAVAILABLE("unavailable", "Impossible de vérifier les harnais pour l'instant : réessayez dans un "
                + "moment, ou enregistrez le quiz sans le publier."),
        /** En cours : elle continue en tâche de fond, le nouvel essai reprend où elle en est. */
        RUNNING("running", "La vérification des harnais prend plus de temps que prévu ; elle continue. "
                + "Réessayez d'enregistrer dans quelques minutes : ce qui est déjà vérifié est conservé."),
        /** Pas commencée : un autre enregistrement du même compte attend déjà une vérification. */
        BUSY("busy", "Un autre enregistrement de votre compte attend déjà la vérification de ses harnais : "
                + "réessayez quand il sera terminé.");

        private final String header;
        private final String message;

        State(String header, String message) {
            this.header = header;
            this.message = message;
        }

        /** Valeur de l'en-tête {@code X-Harness-Check}. */
        public String header() {
            return header;
        }
    }

    private final State state;

    public HarnessCheckUnavailableException(State state) {
        super(state.message);
        this.state = state;
    }

    public State state() {
        return state;
    }
}
