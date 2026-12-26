import React, { useState } from 'react';
import styles from './QuizEditor.module.css';
import { Spinner } from '../Spinner/Spinner';
import { type ReviewCodeQuestion } from './editorTypes';
import { type ReviewAttemptsLabels } from './reviewAttemptsLabels';

interface ManualGradePanelProps {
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
  questions,
  saving,
  labels: t,
  onCancel,
  onSave,
}: ManualGradePanelProps): React.ReactElement {
  const [verdicts, setVerdicts] = useState<Record<number, boolean>>({});

  return (
    <div className={styles.manualGrade}>
      <p className={styles.fieldHint}>{t.manualIntro}</p>
      {questions.map((question, index) => (
        <fieldset key={question.questionId} className={styles.manualQuestion}>
          <legend className={styles.fieldLabel}>
            {question.prompt?.trim() || t.questionFallback(index + 1)}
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
        <button type="button" className={styles.ghostButton} onClick={onCancel} disabled={saving}>
          {t.manualCancel}
        </button>
        <button
          type="button"
          className={styles.primaryButton}
          aria-busy={saving}
          disabled={saving}
          onClick={() => onSave(verdicts)}
        >
          {saving ? <Spinner size={15} tone="current" /> : t.manualSave}
        </button>
      </div>
    </div>
  );
}
