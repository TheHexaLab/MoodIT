package com.moodit.core_service.exception;

/**
 * La publication d'un quiz exige que ses harnais compilent contre le code de départ (#116), et
 * le service d'exécution n'a pas pu le vérifier (injoignable, saturé, sans verdict). Mappée en
 * 503 : rien n'est enregistré, l'enseignant réessaie (ou enregistre sans publier).
 */
public class HarnessCheckUnavailableException extends RuntimeException {
    public HarnessCheckUnavailableException() {
        super("Impossible de vérifier les harnais pour l'instant : réessayez dans un moment, "
                + "ou enregistrez le quiz sans le publier.");
    }
}
