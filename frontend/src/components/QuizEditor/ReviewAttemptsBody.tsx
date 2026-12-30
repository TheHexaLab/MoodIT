import React, { useEffect, useLayoutEffect, useRef, useState } from 'react';
import styles from './QuizEditor.module.css';
import { Spinner } from '../Spinner/Spinner';
import { type MaybePromise, type ReviewAttempt } from './editorTypes';
import { ManualGradePanel } from './ManualGradePanel';
import { defaultReviewAttemptsLabels, type ReviewAttemptsLabels } from './reviewAttemptsLabels';

interface ReviewAttemptsBodyProps {
  quizId: number;
  /** Charge les tentatives à revoir du quiz. */
  onFetch: (quizId: number) => MaybePromise<ReviewAttempt[]>;
  /** Relance la correction d'une tentative ; rejette en cas d'échec. */
  onRegrade: (quizId: number, attemptId: number) => MaybePromise<unknown>;
  /** Note une tentative à la main (#116) ; absent : pas de bouton « Noter manuellement ». */
  onManualGrade?: (
    quizId: number,
    attemptId: number,
    verdicts: Record<number, boolean>,
  ) => MaybePromise<unknown>;
  /** Une relance est partie : le parent met à jour le compteur du quiz. */
  onRegraded: (attemptId: number) => void;
  /** Liste chargée : le parent recale le compteur du quiz sur sa longueur. */
  onLoaded?: (count: number) => void;
  /** Échec du chargement ou d'une relance : message affiché par le parent (ErrorPopup). */
  onError: (message: 'load' | 'regrade' | 'grade') => void;
  labels?: Partial<ReviewAttemptsLabels>;
}

/**
 * Corps « Tentatives à revoir » d'un quiz (#116) : liste des tentatives dont la correction a
 * échoué et que core a gardées (harnais qui n'a pas pu tourner, relance en échec, ou plafond
 * d'échecs sans verdict atteint — cf. REVIEW_REASON, QuizView/quizAttempt.ts), avec le
 * diagnostic, une notation manuelle des seules questions bloquées (ManualGradePanel) et un bouton
 * « Relancer la correction » par tentative. Une relance réussie retire la ligne (la tentative repart en correction ; si elle
 * échoue encore, elle reviendra). Rendu dans la coquille commune par `QuizEditor`.
 */
export function ReviewAttemptsBody({
  quizId,
  onFetch,
  onRegrade,
  onManualGrade,
  onRegraded,
  onLoaded,
  onError,
  labels,
}: ReviewAttemptsBodyProps): React.ReactElement {
  const t = { ...defaultReviewAttemptsLabels, ...labels };
  const [attempts, setAttempts] = useState<ReviewAttempt[] | null>(null);
  const [failed, setFailed] = useState(false);
  const [regrading, setRegrading] = useState<number | null>(null);
  // Tentative dont le panneau de notation manuelle est ouvert (une à la fois).
  const [grading, setGrading] = useState<number | null>(null);
  const [savingGrade, setSavingGrade] = useState(false);
  // Boutons « Noter manuellement », pour leur rendre le focus quand le panneau se referme.
  const gradeButtonRefs = useRef(new Map<number, HTMLButtonElement>());
  // Focus à poser après le retrait d'une ligne relancée : le bouton de la ligne voisine, sinon
  // l'introduction. Sans lui, le focus tombait sur <body>, hors de la fenêtre modale.
  // Lu par ref (pas un état) : posé avec le retrait de la ligne, consommé au rendu qui suit.
  const focusAfterRef = useRef<number | 'intro' | null>(null);
  const buttonRefs = useRef(new Map<number, HTMLButtonElement>());
  const introRef = useRef<HTMLParagraphElement>(null);
  // Effet de MISE EN PAGE : focus posé dans la mise à jour qui retire la ligne (cf. AttemptBar).
  useLayoutEffect(() => {
    const focusAfter = focusAfterRef.current;
    if (focusAfter == null) return;
    focusAfterRef.current = null;
    const target = focusAfter === 'intro' ? introRef.current : buttonRefs.current.get(focusAfter);
    target?.focus();
  }, [attempts]);
  // Rappels du parent lus par ref : définis en ligne, ils changent à chaque rendu du parent, et le
  // chargement ne doit dépendre que du quiz.
  const fetchRef = useRef(onFetch);
  const errorRef = useRef(onError);
  const loadedRef = useRef(onLoaded);
  useEffect(() => {
    fetchRef.current = onFetch;
    errorRef.current = onError;
    loadedRef.current = onLoaded;
  });

  // Chargement : l'état n'est écrit qu'APRÈS la réponse (jamais de façon synchrone dans l'effet).
  // `attempt` change à chaque « Réessayer » et relance l'effet.
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const list = await fetchRef.current(quizId);
        if (cancelled) return;
        setAttempts(list);
        loadedRef.current?.(list.length);
      } catch {
        if (cancelled) return;
        setFailed(true);
        errorRef.current('load');
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [quizId, attempt]);

  const reload = () => {
    setFailed(false);
    setAttempts(null);
    setAttempt((n) => n + 1);
  };

  // « Réessayer » disparaît avec le rechargement (remplacé par le spinner) : le focus passe
  // d'abord sur l'introduction, sinon il tombait sur <body>, hors de la fenêtre modale.
  const retryLoad = () => {
    introRef.current?.focus();
    reload();
  };

  /** Retire une ligne traitée (relancée ou notée) et place le focus sur la voisine. */
  const removeRow = (attempt: ReviewAttempt) => {
    // Depuis l'état COURANT, pas la liste capturée au clic : une relance et une notation
    // manuelle qui se croisent faisaient réapparaître la ligne retirée par la première.
    setAttempts((prev) => {
      const list = prev ?? [];
      const index = list.findIndex((a) => a.attemptId === attempt.attemptId);
      const neighbour = index < 0 ? undefined : (list[index + 1] ?? list[index - 1]);
      focusAfterRef.current = neighbour ? neighbour.attemptId : 'intro';
      return list.filter((a) => a.attemptId !== attempt.attemptId);
    });
    onRegraded(attempt.attemptId);
  };

  const saveGrade = async (attempt: ReviewAttempt, verdicts: Record<number, boolean>) => {
    // Pas pendant une relance (et réciproquement, cf. regrade) : une opération à la fois.
    if (!onManualGrade || savingGrade || regrading != null) return;
    setSavingGrade(true);
    try {
      await onManualGrade(quizId, attempt.attemptId, verdicts);
      setGrading(null);
      removeRow(attempt);
    } catch {
      introRef.current?.focus();
      onError('grade');
      setGrading(null);
      reload();
    } finally {
      setSavingGrade(false);
    }
  };

  const regrade = async (attempt: ReviewAttempt) => {
    // Une relance à la fois : les boutons restent focalisables (aria-disabled), d'où ce garde.
    if (regrading != null || savingGrade) return;
    setRegrading(attempt.attemptId);
    try {
      await onRegrade(quizId, attempt.attemptId);
      if (grading === attempt.attemptId) setGrading(null);
      removeRow(attempt);
    } catch {
      // Focus sur l'introduction AVANT le message d'erreur : la fenêtre d'erreur mémorise
      // l'élément focalisé à son ouverture pour le lui rendre, et le bouton cliqué disparaît
      // avec le rechargement ci-dessous — le focus serait tombé sur <body>, hors de la fenêtre.
      introRef.current?.focus();
      onError('regrade');
      // Refus (409 : déjà relancée par un autre enseignant, ou plus à revoir) : la liste et la
      // pastille se recalent sur le serveur, au lieu de garder une ligne qui renverrait 409.
      reload();
    } finally {
      setRegrading(null);
    }
  };

  return (
    <div className={styles.field}>
      <p className={styles.fieldHint} ref={introRef} tabIndex={-1}>
        {t.intro}
      </p>
      <div className={styles.list}>
        {attempts == null && !failed && (
          <div className={styles.listLoading} role="status" aria-live="polite" aria-busy="true">
            <Spinner size={26} />
            <span>{t.loading}</span>
          </div>
        )}
        {failed && (
          <button type="button" className={styles.addButton} onClick={retryLoad}>
            {t.retry}
          </button>
        )}
        {attempts?.length === 0 && <p className={styles.listEmpty}>{t.empty}</p>}
        {attempts?.map((attempt) => (
          <div key={attempt.attemptId} className={styles.reviewItem}>
          <div className={[styles.listRow, styles.listRowStatic].join(' ')}>
            <div className={styles.rowBody}>
              <div className={styles.rowTitleLine}>
                <span className={styles.rowTitle}>{attempt.studentName}</span>
                <span className={[styles.badge, styles.badgeDraft].join(' ')}>
                  {t.attemptLabel(attempt.attemptNo)}
                </span>
              </div>
              <span className={styles.rowSub}>
                {t.attemptSub(attempt.submittedAt ?? null, attempt.noVerdictFailures)}
              </span>
              {attempt.reviewReason && (
                <details className={styles.reviewReason}>
                  <summary>{t.reasonTitle}</summary>
                  <pre>{attempt.reviewReason}</pre>
                </details>
              )}
            </div>
            {onManualGrade && (attempt.codeQuestions?.length ?? 0) > 0 && (
              <button
                type="button"
                className={styles.addLinkButton}
                aria-label={t.manualGradeAria(attempt.studentName, attempt.attemptNo)}
                aria-expanded={grading === attempt.attemptId}
                aria-controls={`manual-grade-${attempt.attemptId}`}
                ref={(el) => {
                  if (el) gradeButtonRefs.current.set(attempt.attemptId, el);
                  else gradeButtonRefs.current.delete(attempt.attemptId);
                }}
                aria-disabled={regrading != null || savingGrade}
                onClick={() => {
                  if (regrading != null || savingGrade) return;
                  setGrading((g) => (g === attempt.attemptId ? null : attempt.attemptId));
                }}
              >
                {t.manualGrade}
              </button>
            )}
            <button
              type="button"
              className={styles.addLinkButton}
              aria-label={t.regradeAria(attempt.studentName, attempt.attemptNo)}
              aria-busy={regrading === attempt.attemptId}
              // aria-disabled et non disabled : un bouton désactivé perd le focus, qui sortait
              // alors de la fenêtre modale.
              aria-disabled={regrading != null || savingGrade}
              ref={(el) => {
                if (el) buttonRefs.current.set(attempt.attemptId, el);
                else buttonRefs.current.delete(attempt.attemptId);
              }}
              onClick={() => void regrade(attempt)}
            >
              {regrading === attempt.attemptId ? <Spinner size={15} /> : t.regrade}
            </button>
          </div>
          {grading === attempt.attemptId && attempt.codeQuestions && (
            <ManualGradePanel
              id={`manual-grade-${attempt.attemptId}`}
              questions={attempt.codeQuestions}
              saving={savingGrade || regrading != null}
              labels={t}
              onCancel={() => {
                // Le bouton cliqué disparaît avec le panneau : le focus revient à celui qui l'a
                // ouvert, sinon il tombait sur <body>, hors de la fenêtre modale.
                gradeButtonRefs.current.get(attempt.attemptId)?.focus();
                setGrading(null);
              }}
              onSave={(verdicts) => void saveGrade(attempt, verdicts)}
            />
          )}
          </div>
        ))}
      </div>
    </div>
  );
}
