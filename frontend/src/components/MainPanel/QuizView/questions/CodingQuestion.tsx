import React from 'react';
import styles from './questions.module.css';
import { Check } from '../../../../assets/Check';
import { X } from '../../../../assets/X';
import { CodeEditor } from '../../../QuizEditor/CodeEditor';
import { type CodingTestResult } from '../quizAttempt';
import { type QuestionViewProps } from './types';
import { defaultQuestionLabels, type QuestionLabels } from './questionLabels';

/**
 * Langages SANS exécution autonome utile → pas de bouton « play » :
 *  - SQL : la requête a besoin des données de test (fournies par le harnais, secret côté étudiant) ;
 *  - HTML / JSX / TSX : ne s'exécutent pas seuls (validés via un harnais JS).
 * Ces langages restent testables via l'onglet « Tester » / la soumission (qui exécute les harnais).
 */
const NO_STANDALONE_RUN = new Set(['sql', 'html', 'jsx', 'tsx']);

/**
 * Question Code : réutilise notre éditeur de code « façon IDE » (`CodeEditor` :
 * gouttière, coloration syntaxique, auto-indentation…), pré-rempli avec `start_code`.
 * La vraie exécution des harnais est SERVEUR ; en révision, l'éditeur passe en lecture
 * seule et `result.tests` liste le verdict par cas (✓/✗), ou vaut `null` faute de verdict
 * (question sans harnais, ou aucun verdict enregistré pour les harnais actuels).
 */
export function CodingQuestion({
  question,
  mode,
  answer,
  result,
  onChange,
  labels,
  onRunCode,
}: QuestionViewProps): React.ReactElement {
  const t = { ...defaultQuestionLabels, ...labels };
  const review = mode === 'review';
  // En révision, on affiche le code RÉELLEMENT soumis (vérité serveur, porté par
  // `result.submittedCode`) — et NON l'état `answer`, réinitialisé au squelette de départ
  // (`startCode`) au chargement d'une tentative passée. En passation, on édite `answer`.
  const code =
    review && result?.submittedCode != null
      ? result.submittedCode
      : answer?.kind === 'coding'
        ? answer.code
        : question.startCode ?? '';
  const language = question.language?.name;
  // Le « play » n'a de sens que si le langage s'exécute seul (cf. NO_STANDALONE_RUN).
  const runnable = !!language && !NO_STANDALONE_RUN.has(language.toLowerCase());

  return (
    <div>
      {review && <span className={styles.codeLabel}>{t.yourAnswer}</span>}
      {/* Clé = id de la question : au changement de question, l'éditeur est remonté, ce qui
          FERME la console d'exécution (et efface sa sortie) restée ouverte sur la précédente. */}
      <CodeEditor
        key={question.id}
        value={code}
        onChange={(next) => onChange({ kind: 'coding', code: next })}
        language={language}
        readOnly={review}
        minRows={8}
        ariaLabel={t.codeAria(language ?? 'Code')}
        // Bouton « play » : exécute le code courant dans le sandbox (hors révision, langage autonome).
        onRun={onRunCode && !review && runnable ? (src) => onRunCode({ language, code: src }) : undefined}
        runLabel={t.runCode}
      />

      {review && <TestResults tests={result?.tests} labels={t} />}
    </div>
  );
}

/** Verdict des harnais en révision, ou mention « Non évalué » faute de verdict. */
function TestResults({
  tests,
  labels,
}: {
  tests: CodingTestResult[] | null | undefined;
  labels: QuestionLabels;
}): React.ReactElement {
  if (tests == null) {
    // Pas de verdicts. Un résultat n'est lu qu'une fois la tentative corrigée (`done`), donc
    // jamais pendant la correction asynchrone : la cause est PERMANENTE — question sans harnais,
    // ou aucun verdict enregistré pour ses harnais ACTUELS (harnais modifiés après la correction,
    // question ajoutée après la tentative ; CodeGrading.pending côté core). Un spinner
    // « évaluation en cours » tournait donc indéfiniment : mention fixe « Non évalué ». La
    // maquette (grading.ts) rend un verdict par harnais : seule une question sans harnais y donne
    // `null`.
    return <p className={styles.testNote}>{labels.notEvaluated}</p>;
  }
  const totalWeight = tests.reduce((sum, test) => sum + test.weight, 0);
  // Quiz formatif : la question non corrigeable vaut 0 (#116) — le dire une fois, au-dessus.
  const notGraded = tests.some((t) => !t.passed && t.reason === 'not_graded');
  // Erreur de compilation du code seul (#116) : la même pour chaque cas, puisque c'est le même
  // code. Montrée UNE fois sous la liste quand tous les cas qui en portent une ont la même ;
  // sinon sous chaque cas.
  const shownDetails = tests.filter((t) => !t.passed && !t.detail && t.reasonDetail);
  const sharedDetail =
    shownDetails.length > 1 && shownDetails.every((t) => t.reasonDetail === shownDetails[0].reasonDetail)
      ? shownDetails[0].reasonDetail
      : null;

  return (
    <div className={styles.testsBlock}>
      <span className={styles.codeLabel}>{labels.testsResult}</span>
      {notGraded && <p className={styles.testNotice}>{labels.notGradedNotice}</p>}
      <div className={styles.tests}>
        {tests.map((t, i) => (
          <div key={i} className={styles.testRow}>
            <span
              className={[
                styles.statusIcon,
                t.passed ? styles.statusOk : styles.statusBad,
                t.passed ? styles.statusIconCircle : styles.statusIconCircleBad,
              ].join(' ')}
            >
              {t.passed ? <Check width={14} height={14} /> : <X width={12} height={12} />}
            </span>
            <span className={styles.testName}>{t.name}</span>
            <span
              className={[styles.testScore, t.passed ? styles.testScorePass : styles.testScoreFail].join(
                ' '
              )}
            >
              {t.passed ? '+' : '−'}
              {t.weight}/{totalWeight}
            </span>
            {/* Raison de l'échec (#116) : phrase fixe, et l'erreur de compilation du code seul
                quand le diagnostic du serveur (« Tester ») n'est pas là pour la montrer. */}
            {!t.passed && t.reason && labels.failureReasons[t.reason] && (
              <span className={styles.testReason}>{labels.failureReasons[t.reason]}</span>
            )}
            {!t.passed && !t.detail && t.reasonDetail && !sharedDetail && (
              <ReasonDetail text={t.reasonDetail} label={labels.reasonDetailAria(t.name)} />
            )}
            {/* Diagnostic du serveur (« Tester » seulement) : sans lui, un harnais refusé ne
                montrait qu'une croix, sans dire quelle forme écrire. */}
            {!t.passed && t.detail && (t.detail.trimEnd().includes('\n') ? (
              // Sortie de plusieurs lignes (compilateur) : jamais enroulée, pour garder les repères
              // « ^~~ » sous leurs colonnes ; le bloc défile, donc il est focalisable au clavier.
              // `trimEnd` : un stderr d'une ligne arrive avec son saut de ligne final.
              <pre
                className={[styles.testDetail, styles.testDetailOutput].join(' ')}
                tabIndex={0}
                role="region"
                aria-label={labels.testDetailAria(t.name)}
              >
                {t.detail}
              </pre>
            ) : (
              // Phrase d'une ligne (refus d'un harnais, nom réservé) : enroulée aux espaces.
              <pre className={styles.testDetail}>{t.detail}</pre>
            ))}
          </div>
        ))}
      </div>
      {sharedDetail && (
        <ReasonDetail text={sharedDetail} label={labels.sharedReasonDetailAria} shared />
      )}
    </div>
  );
}

/**
 * Texte d'une raison montré à l'étudiant (#116) : sortie du compilateur (plusieurs lignes, jamais
 * enroulée, bloc défilant donc focalisable) ou motif d'un refus (une phrase, enroulée aux espaces
 * et lue avec la ligne du cas, sans région à part) — même règle que le diagnostic du « Tester ».
 */
function ReasonDetail({
  text,
  label,
  shared = false,
}: {
  text: string;
  label: string;
  shared?: boolean;
}): React.ReactElement {
  const sharedClass = shared ? styles.testDetailShared : '';
  if (!text.trimEnd().includes('\n')) {
    return <pre className={[styles.testDetail, sharedClass].join(' ')}>{text}</pre>;
  }
  return (
    <pre
      className={[styles.testDetail, styles.testDetailOutput, sharedClass].join(' ')}
      tabIndex={0}
      role="region"
      aria-label={label}
    >
      {text}
    </pre>
  );
}
