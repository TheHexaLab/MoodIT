import React, { useEffect } from 'react';
import styles from './ErrorPopup.module.css';
import { Popup } from '../Popup/Popup';
import { PopupVariant } from '../Popup/popupVariant';
import { usePopupController } from '../Popup/popupController';
import { defaultLabels } from './labels.ts';
import type { ErrorPopupLabels } from './types.ts';

// Ré-export de l'API publique : les consommateurs importent toujours ce type depuis ce module.
export type { ErrorPopupLabels } from './types.ts';

interface ErrorPopupProps {
  /** Message décrivant l'erreur. */
  content: string;
  /** Fermeture (clic en dehors, bouton « fermer »). */
  onClose: (...args: unknown[]) => unknown;
  /** Si fourni, affiche un bouton « réessayer » qui exécute cette action. */
  onRetry?: (...args: unknown[]) => unknown;
  /** Surcharge des textes ; seuls les champs fournis remplacent les défauts. */
  labels?: Partial<ErrorPopupLabels>;
}

/**
 * Petit popup d'erreur réutilisable (même esprit que DeleteConfirmationPopup).
 * Affiche un titre, un message, un bouton « fermer » et, optionnellement, « réessayer ».
 */
export function ErrorPopup({
  content,
  onClose,
  onRetry,
  labels,
}: ErrorPopupProps): React.ReactElement {
  const t = { ...defaultLabels, ...labels };

  const popup = usePopupController();
  const { requestClose } = popup;

  // « Entrée » ferme le popup (raccourci, comme un clic sur « fermer »).
  // Ecoute en phase CAPTURE + stopPropagation : on intercepte la touche avant
  // qu'elle n'atteigne un champ sous-jacent (ex. la zone de saisie de ChannelView,
  // qui sinon enverrait un message en meme temps qu'on ferme le popup).
  // (Échap est géré par la coquille Popup.)
  useEffect(() => {
    function handleKeyDown(event: KeyboardEvent) {
      if (event.key !== 'Enter') return;
      event.preventDefault();
      event.stopPropagation();
      requestClose(onClose);
    }
    window.addEventListener('keydown', handleKeyDown, true);
    return () => window.removeEventListener('keydown', handleKeyDown, true);
  }, [onClose, requestClose]);

  return (
    <Popup
      variant={PopupVariant.Alert}
      label={t.title}
      onClose={onClose}
      controller={popup}
      className={styles['error-popup']}
    >
      <div>
        <h1>{t.title}</h1>
        {/* Focalisable : un long message (diagnostic de compilateur, #116) défile, et une zone
            qui défile doit pouvoir se faire défiler au clavier. Le focus initial reste sur
            « fermer » (data-autofocus). */}
        {/* Pas de nom ARIA : un paragraphe n'en porte pas (son texte est lu tel quel). */}
        <p tabIndex={0}>{content}</p>
      </div>
      <div>
        <button
          type="button"
          className={onRetry ? styles.secondary : styles.primary}
          data-autofocus
          onClick={() => requestClose(onClose)}
        >
          {t.close}
        </button>
        {onRetry && (
          <button type="button" className={styles.primary} onClick={() => requestClose(onRetry)}>
            {t.retry}
          </button>
        )}
      </div>
    </Popup>
  );
}
