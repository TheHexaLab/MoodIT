import React, { useState } from 'react';
import styles from './QuizEditor.module.css';
import { Spinner } from '../Spinner/Spinner';
import { type ReviewCodeQuestion } from './editorTypes';
import { type ReviewAttemptsLabels } from './reviewAttemptsLabels';

interface ManualGradePanelProps {
  /** id du panneau, référencé par l'aria-controls du bouton qui l'ouvre. */
  id: string;
  questions: ReviewCodeQuestion[];
  saving: boolean;
  labels: ReviewAttemptsLabels;
  onCancel: () => void;
  /** Verdict par cas de test (id → réussi) ; un cas non coché vaut 0. */
  onSave: (verdicts: Record<number, boolean>) => void;
}

/**
 * Notation MANUELLE d'une tentative « à revoir » (#116), déployée sous sa ligne (pas de fenêtre
 * de plus par-dessus la coquille du QuizEditor) : code soumis de chaque question Code et ses cas
 * de test à cocher. Tout est décoché au départ : la note ne monte que par un choix explicite.
 */
export function ManualGradePanel({
  id,
  questions,
  saving,
  labels: t,
  onCancel,
  onSave,
}: ManualGradePanelProps): React.ReactElement {
  const [verdicts, setVerdicts] = useState<Record<number, boolean>>({});

  return (
    // Échap ferme le PANNEAU (saisie non enregistrée) et pas tout l'éditeur : sans ce
    // gestionnaire interne, la coquille fermait sans confirmation et les cases cochées étaient
    // perdues (CLAUDE.md : un Échap interne appelle stopPropagation()).
    <div
      className={styles.manualGrade}
      id={id}
      onKeyDown={(e) => {
        if (e.key !== 'Escape') return;
        e.stopPropagation();
        e.preventDefault();
        if (!saving) onCancel();
      }}
    >
      <p className={styles.fieldHint}>{t.manualIntro}</p>
      {questions.map((question, index) => (
        <fieldset key={question.questionId} className={styles.manualQuestion}>
          <legend className={styles.fieldLabel}>
            {/* « Question N » d'après la position dans le quiz : le diagnostic la nomme ainsi. */}
            {t.questionFallback(question.position ?? index + 1)}
            {question.prompt?.trim() ? ` — ${question.prompt.trim()}` : ''}
            {question.language ? ` · ${question.language}` : ''}
          </legend>
          {question.code?.trim() ? (
            <pre className={styles.manualCode}>{question.code}</pre>
          ) : (
            <p className={styles.rowSub}>{t.noCode}</p>
          )}
          {question.testCases.map((testCase) => (
            <label key={testCase.testCaseId} className={styles.manualCase}>
              <input
                type="checkbox"
                checked={verdicts[testCase.testCaseId] === true}
                disabled={saving}
                onChange={(e) =>
                  setVerdicts((v) => ({ ...v, [testCase.testCaseId]: e.target.checked }))
                }
              />
              {t.testCaseLabel(testCase.name, testCase.weight)}
            </label>
          ))}
        </fieldset>
      ))}
      <div className={styles.manualActions}>
        {/* aria-disabled et non disabled : un bouton désactivé perd le focus, qui sortait
            alors de la fenêtre modale (même parade que « Relancer »). */}
        <button
          type="button"
          className={styles.ghostButton}
          aria-disabled={saving}
          onClick={() => {
            if (!saving) onCancel();
          }}
        >
          {t.manualCancel}
        </button>
        {/* Raccourci de la relecture (#116, refonte : #280) : tous les cas à 0, quelles que
            soient les cases cochées — un code faux qui force une relecture ne coûte qu'un clic. */}
        <button
          type="button"
          className={styles.ghostButton}
          aria-disabled={saving}
          aria-label={t.manualZeroAria}
          onClick={() => {
            if (saving) return;
            onSave(
              Object.fromEntries(
                questions.flatMap((q) => q.testCases.map((c) => [c.testCaseId, false] as const))
              )
            );
          }}
        >
          {t.manualZero}
        </button>
        <button
          type="button"
          className={styles.primaryButton}
          aria-busy={saving}
          aria-disabled={saving}
          aria-label={t.manualSave}
          onClick={() => {
            if (!saving) onSave(verdicts);
          }}
        >
          {saving ? <Spinner size={15} tone="current" /> : t.manualSave}
        </button>
      </div>
    </div>
  );
}
