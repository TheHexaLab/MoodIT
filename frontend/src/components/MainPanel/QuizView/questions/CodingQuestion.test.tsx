import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, screen, fireEvent, cleanup } from '@testing-library/react';
import { CodingQuestion } from './CodingQuestion';
import { type Question } from '../../../../types/domain';
import { type QuestionAnswer, type QuestionResult } from '../quizAttempt';

// jsdom ne fournit pas ResizeObserver, utilisé par CodeEditor (auto-dimensionnement).
// On pose un stub inerte (aucun comportement à observer sous jsdom).
if (typeof globalThis.ResizeObserver === 'undefined') {
  globalThis.ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
}

afterEach(cleanup);

/** Question Code minimale. `languageName` alimente question.language.name. */
function codingQuestion(languageName = 'Python', overrides: Partial<Question> = {}): Question {
  return {
    id: 1,
    prompt: 'Prompt',
    qType: 'coding',
    totalScore: 5,
    startCode: 'print("hi")',
    language: { id: 1, name: languageName },
    ...overrides,
  };
}

const noop = () => {};

/** Le textarea de l'éditeur de code (aria-label = codeAria(langue)). */
function codeTextarea(): HTMLTextAreaElement {
  return screen.getByRole('textbox') as HTMLTextAreaElement;
}

/** Le bouton « play » s'il est présent (aria-label = runLabel « Exécuter »). */
function runButton(): HTMLButtonElement | null {
  return screen.queryByRole('button', { name: 'Exécuter' }) as HTMLButtonElement | null;
}

describe('CodingQuestion — rendu de l’éditeur', () => {
  it('pré-remplit avec answer.code quand présent', () => {
    const answer: QuestionAnswer = { kind: 'coding', code: 'let x = 1;' };
    render(
      <CodingQuestion question={codingQuestion()} mode="answer" answer={answer} onChange={noop} />
    );
    expect(codeTextarea().value).toBe('let x = 1;');
  });

  it('se rabat sur question.startCode sans réponse', () => {
    render(
      <CodingQuestion
        question={codingQuestion()}
        mode="answer"
        answer={undefined}
        onChange={noop}
      />
    );
    expect(codeTextarea().value).toBe('print("hi")');
  });

  it('code vide si ni answer ni startCode', () => {
    const q = codingQuestion('Python', { startCode: undefined });
    render(<CodingQuestion question={q} mode="answer" answer={undefined} onChange={noop} />);
    expect(codeTextarea().value).toBe('');
  });

  it('aria-label du textarea reflète le langage', () => {
    render(
      <CodingQuestion
        question={codingQuestion('Python')}
        mode="answer"
        answer={undefined}
        onChange={noop}
      />
    );
    expect(screen.getByLabelText('Éditeur de code (Python)')).toBeTruthy();
  });

  it('affiche l’étiquette du langage', () => {
    render(
      <CodingQuestion
        question={codingQuestion('Python')}
        mode="answer"
        answer={undefined}
        onChange={noop}
      />
    );
    expect(screen.getByText('Python')).toBeTruthy();
  });
});

describe('CodingQuestion — saisie (onChange)', () => {
  it('la frappe remonte onChange({kind:coding, code})', () => {
    const onChange = vi.fn();
    render(
      <CodingQuestion
        question={codingQuestion()}
        mode="answer"
        answer={{ kind: 'coding', code: '' }}
        onChange={onChange}
      />
    );
    fireEvent.change(codeTextarea(), { target: { value: 'x = 42' } });
    expect(onChange).toHaveBeenCalledWith({ kind: 'coding', code: 'x = 42' });
  });
});

describe('CodingQuestion — bouton play (onRunCode + runnable)', () => {
  it('langage exécutable + onRunCode + mode answer → bouton présent', () => {
    render(
      <CodingQuestion
        question={codingQuestion('Python')}
        mode="answer"
        answer={undefined}
        onChange={noop}
        onRunCode={vi.fn()}
      />
    );
    expect(runButton()).not.toBeNull();
  });

  it('clic play appelle onRunCode avec {language, code}', () => {
    const onRunCode = vi.fn().mockResolvedValue({
      stdout: '',
      stderr: '',
      exitCode: 0,
      signal: null,
      compileOutput: null,
      timedOut: false,
    });
    const answer: QuestionAnswer = { kind: 'coding', code: 'print(1)' };
    render(
      <CodingQuestion
        question={codingQuestion('Python')}
        mode="answer"
        answer={answer}
        onChange={noop}
        onRunCode={onRunCode}
      />
    );
    fireEvent.click(runButton()!);
    expect(onRunCode).toHaveBeenCalledWith({ language: 'Python', code: 'print(1)' });
  });

  it('sans onRunCode → pas de bouton play', () => {
    render(
      <CodingQuestion
        question={codingQuestion('Python')}
        mode="answer"
        answer={undefined}
        onChange={noop}
      />
    );
    expect(runButton()).toBeNull();
  });

  it('langage NON autonome (SQL) → pas de bouton play même avec onRunCode', () => {
    render(
      <CodingQuestion
        question={codingQuestion('SQL')}
        mode="answer"
        answer={undefined}
        onChange={noop}
        onRunCode={vi.fn()}
      />
    );
    expect(runButton()).toBeNull();
  });

  it('langage non autonome HTML → pas de bouton play', () => {
    render(
      <CodingQuestion
        question={codingQuestion('HTML')}
        mode="answer"
        answer={undefined}
        onChange={noop}
        onRunCode={vi.fn()}
      />
    );
    expect(runButton()).toBeNull();
  });

  it('JSX / TSX → pas de bouton play (insensible à la casse)', () => {
    const { unmount } = render(
      <CodingQuestion
        question={codingQuestion('jsx')}
        mode="answer"
        answer={undefined}
        onChange={noop}
        onRunCode={vi.fn()}
      />
    );
    expect(runButton()).toBeNull();
    unmount();
    render(
      <CodingQuestion
        question={codingQuestion('TSX')}
        mode="answer"
        answer={undefined}
        onChange={noop}
        onRunCode={vi.fn()}
      />
    );
    expect(runButton()).toBeNull();
  });

  it('en review, pas de bouton play même si exécutable + onRunCode', () => {
    render(
      <CodingQuestion
        question={codingQuestion('Python')}
        mode="review"
        answer={{ kind: 'coding', code: 'print(1)' }}
        onChange={noop}
        onRunCode={vi.fn()}
        result={{ questionId: 1, earned: 0, max: 5, tests: [] }}
      />
    );
    expect(runButton()).toBeNull();
  });
});

describe('CodingQuestion — mode review (lecture seule + TestResults)', () => {
  it('éditeur en lecture seule (textarea readOnly)', () => {
    render(
      <CodingQuestion
        question={codingQuestion('Python')}
        mode="review"
        answer={{ kind: 'coding', code: 'print(1)' }}
        onChange={noop}
        result={{ questionId: 1, earned: 0, max: 5, tests: null }}
      />
    );
    expect(codeTextarea().readOnly).toBe(true);
  });

  it('affiche le libellé « Ta réponse »', () => {
    render(
      <CodingQuestion
        question={codingQuestion('Python')}
        mode="review"
        answer={{ kind: 'coding', code: 'print(1)' }}
        onChange={noop}
        result={{ questionId: 1, earned: 0, max: 5, tests: [] }}
      />
    );
    expect(screen.getByText('Ta réponse')).toBeTruthy();
  });

  it('result.tests null → mention fixe « Non évalué », sans spinner (cause permanente)', () => {
    render(
      <CodingQuestion
        question={codingQuestion('Python')}
        mode="review"
        answer={{ kind: 'coding', code: 'print(1)' }}
        onChange={noop}
        result={{ questionId: 1, earned: 0, max: 5, tests: null }}
      />
    );
    expect(
      screen.getByText('Non évalué : aucun verdict de test n’est disponible pour cette question.')
    ).toBeTruthy();
    expect(document.querySelector('[class*="spinner"]')).toBeNull();
  });

  it('result.tests fourni → une ligne par harnais avec nom et verdict', () => {
    const result: QuestionResult = {
      questionId: 1,
      earned: 3,
      max: 5,
      tests: [
        { name: 'Cas simple', passed: true, weight: 3 },
        { name: 'Cas limite', passed: false, weight: 2 },
      ],
    };
    render(
      <CodingQuestion
        question={codingQuestion('Python')}
        mode="review"
        answer={{ kind: 'coding', code: 'print(1)' }}
        onChange={noop}
        result={result}
      />
    );
    expect(screen.getByText('Cas simple')).toBeTruthy();
    expect(screen.getByText('Cas limite')).toBeTruthy();
    expect(screen.getByText('Résultat des tests')).toBeTruthy();
    // Score par harnais : +3/5 (réussi) et −2/5 (échoué), total = 5.
    expect(screen.getByText('+3/5')).toBeTruthy();
    expect(screen.getByText('−2/5')).toBeTruthy();
  });

  /** Rend la révision avec un harnais en échec portant le diagnostic `detail`. */
  function renderDetail(detail: string) {
    render(
      <CodingQuestion
        question={codingQuestion('C')}
        mode="review"
        answer={{ kind: 'coding', code: 'int main() {}' }}
        onChange={noop}
        result={{
          questionId: 1, earned: 0, max: 5,
          tests: [{ name: 'Cas limite', passed: false, weight: 5, detail }],
        }}
      />
    );
  }

  /** Rend la révision avec ces verdicts (vue de l'étudiant : sans `detail`). */
  function renderTests(tests: import('../quizAttempt').CodingTestResult[]) {
    render(
      <CodingQuestion
        question={codingQuestion('C')}
        mode="review"
        answer={{ kind: 'coding', code: 'int main() {}' }}
        onChange={noop}
        result={{ questionId: 1, earned: 0, max: 5, tests }}
      />
    );
  }

  it('raison d’un échec (#116) : phrase fixe sous le cas, rien sur un cas réussi', () => {
    renderTests([
      { name: 'Lent', passed: false, weight: 1, reason: 'time_limit' },
      { name: 'Juste', passed: true, weight: 1 },
      { name: 'Faux', passed: false, weight: 1, reason: 'failed' },
    ]);
    expect(screen.getByText('Temps limite dépassé : ton code est trop lent ou ne se termine pas.')).toBeTruthy();
    expect(screen.getByText('Résultat incorrect, ou erreur pendant l’exécution.')).toBeTruthy();
    expect(screen.queryByText(/pas pu être corrigée/)).toBeNull();
  });

  it('erreur de compilation du code seul : raison + sortie du compilateur dans un bloc défilant', () => {
    const output = "main.c:1:5: error: expected ';'\n    1 | int x";
    renderTests([
      { name: 'Cas', passed: false, weight: 1, reason: 'compile_error', reasonDetail: output },
    ]);
    expect(screen.getByText('Ton code ne compile pas.')).toBeTruthy();
    const region = screen.getByRole('region', { name: 'Message du correcteur sur ton code (« Cas »)' });
    expect(region.textContent).toBe(output);
    expect(region.tabIndex).toBe(0);
  });

  it('même erreur de compilation sur tous les cas : un seul bloc, sous la liste', () => {
    const output = 'seul.c:2: error\nseul.c:3: error';
    renderTests([
      { name: 'A', passed: false, weight: 1, reason: 'compile_error', reasonDetail: output },
      { name: 'B', passed: false, weight: 1, reason: 'compile_error', reasonDetail: output },
    ]);
    expect(screen.getAllByText('Ton code ne compile pas.')).toHaveLength(2);
    const regions = screen.getAllByRole('region');
    expect(regions).toHaveLength(1);
    expect(regions[0].getAttribute('aria-label')).toBe('Message du correcteur sur ton code');
    expect(regions[0].textContent).toBe(output);
  });

  it('motif d’un refus (une phrase) : enroulé aux espaces, sans région défilante', () => {
    const motif = 'Le nom de classe « MooditX » est réservé par la notation. Renommer la classe.';
    renderTests([{ name: 'A', passed: false, weight: 1, reason: 'refused', reasonDetail: motif }]);
    expect(screen.getByText('Code refusé à la correction.')).toBeTruthy();
    const detail = screen.getByText(motif);
    expect(detail.className).not.toMatch(/testDetailOutput/);
    expect(screen.queryByRole('region')).toBeNull();
  });

  it('avis « vaut 0 » surchargeable (popup « Tester » de l’enseignant)', () => {
    render(
      <CodingQuestion
        question={codingQuestion('C')}
        mode="review"
        answer={{ kind: 'coding', code: 'x' }}
        onChange={noop}
        labels={{ notGradedNotice: 'Avis enseignant' }}
        result={{ questionId: 1, earned: 0, max: 1, tests: [{ name: 'A', passed: false, weight: 1, reason: 'not_graded' }] }}
      />
    );
    expect(screen.getByText('Avis enseignant')).toBeTruthy();
    expect(screen.queryByText(/vaut 0 pour ce quiz/)).toBeNull();
  });

  it('question formative non corrigeable : avis « vaut 0 » au-dessus des cas', () => {
    renderTests([
      { name: 'A', passed: false, weight: 1, reason: 'not_graded' },
      { name: 'B', passed: false, weight: 1, reason: 'time_limit' },
    ]);
    expect(
      screen.getByText('Cette question n’a pas pu être corrigée automatiquement : elle vaut 0 pour ce quiz.')
    ).toBeTruthy();
    expect(screen.getByText('Non corrigé automatiquement.')).toBeTruthy();
  });

  it('raison inconnue (serveur plus récent) ou absente (verdict ancien) : rien d’affiché', () => {
    renderTests([
      { name: 'X', passed: false, weight: 1, reason: 'nouvelle' as never },
      { name: 'Y', passed: false, weight: 1 },
    ]);
    expect(screen.getByText('X')).toBeTruthy();
    expect(document.querySelector('[class*="testReason"]')).toBeNull();
  });

  it('diagnostic de plusieurs lignes (compilateur) : bloc non enroulé, défilant et focalisable', () => {
    const output = "main.c:1:5: error: expected ';'\n    1 | int x\n      |     ^~";
    renderDetail(output);
    const region = screen.getByRole('region', { name: 'Diagnostic du harnais « Cas limite »' });
    expect(region.tagName).toBe('PRE');
    expect(region.textContent).toBe(output);
    expect(region.className).toMatch(/testDetailOutput/);
    // Défilant : parcouru au clavier (WCAG 2.1.1, règle axe scrollable-region-focusable).
    expect(region.tabIndex).toBe(0);
  });

  it('diagnostic d’une seule ligne (refus du harnais) : enroulé aux espaces, sans région focalisable', () => {
    const sentence = 'Ce harnais importe un framework de test, ce qui n’est pas permis ici.';
    renderDetail(sentence);
    const detail = screen.getByText(sentence);
    expect(detail.tagName).toBe('PRE');
    expect(detail.className).toMatch(/testDetail/);
    expect(detail.className).not.toMatch(/testDetailOutput/);
    expect(detail.hasAttribute('tabindex')).toBe(false);
    expect(screen.queryByRole('region')).toBeNull();
  });

  it('stderr d’une ligne avec son saut de ligne final : phrase enroulée, sans région focalisable', () => {
    renderDetail('attendu 5\n');
    const detail = screen.getByText('attendu 5');
    expect(detail.tagName).toBe('PRE');
    expect(detail.className).not.toMatch(/testDetailOutput/);
    expect(detail.hasAttribute('tabindex')).toBe(false);
    expect(screen.queryByRole('region')).toBeNull();
  });

  it('libellé du diagnostic surchargeable (labels.testDetailAria)', () => {
    render(
      <CodingQuestion
        question={codingQuestion('C')}
        mode="review"
        answer={{ kind: 'coding', code: '' }}
        onChange={noop}
        labels={{ testDetailAria: (name) => `SORTIE_${name}` }}
        result={{
          questionId: 1, earned: 0, max: 5,
          tests: [{ name: 'Cas', passed: false, weight: 5, detail: 'a\nb' }],
        }}
      />
    );
    expect(screen.getByRole('region', { name: 'SORTIE_Cas' })).toBeTruthy();
  });

  it('affiche result.submittedCode (code soumis) et NON le template, même si answer vaut le squelette', () => {
    // Relecture d'une tentative passée : `answer` est réinitialisé au startCode ; c'est
    // `result.submittedCode` (vérité serveur) qui doit être affiché.
    render(
      <CodingQuestion
        question={codingQuestion('Python')}
        mode="review"
        answer={{ kind: 'coding', code: 'print("hi")' }}
        onChange={noop}
        result={{ questionId: 1, earned: 5, max: 5, submittedCode: 'x = 42', tests: [] }}
      />
    );
    expect(codeTextarea().value).toBe('x = 42');
  });

  it('les langages non autonomes restent éditables/révisables (SQL en review, lecture seule)', () => {
    render(
      <CodingQuestion
        question={codingQuestion('SQL')}
        mode="review"
        answer={{ kind: 'coding', code: 'SELECT 1' }}
        onChange={noop}
        result={{ questionId: 1, earned: 0, max: 5, tests: [] }}
      />
    );
    expect(codeTextarea().value).toBe('SELECT 1');
    expect(codeTextarea().readOnly).toBe(true);
  });
});
