package com.moodit.core_service.exception;

/**
 * La publication d'un quiz exige que ses harnais compilent contre le code de départ (#116), et
 * ce n'est pas encore établi : la vérification est encore en cours ({@link #inProgress()} — elle
 * continue en tâche de fond, le nouvel essai reprend où elle en est) ou impossible pour l'instant
 * (service d'exécution injoignable, saturé). Mappée en 503 : rien n'est enregistré.
 */
public class HarnessCheckUnavailableException extends RuntimeException {
    private final boolean inProgress;

    public HarnessCheckUnavailableException(boolean inProgress) {
        super(inProgress
                ? "La vérification des harnais prend plus de temps que prévu ; elle continue. Réessayez "
                        + "d'enregistrer dans quelques minutes : ce qui est déjà vérifié est conservé."
                : "Impossible de vérifier les harnais pour l'instant : réessayez dans un moment, "
                        + "ou enregistrez le quiz sans le publier.");
        this.inProgress = inProgress;
    }

    public boolean inProgress() {
        return inProgress;
    }
}
