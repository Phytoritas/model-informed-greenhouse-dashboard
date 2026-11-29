import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { LocaleProvider } from '../../i18n/LocaleProvider';
import { LOCALE_STORAGE_KEY } from '../../i18n/locale';
import ModelScenarioWorkbench from './ModelScenarioWorkbench';

const fetchMock = vi.fn();

const HEAT_STRESS_VIOLATION = {
  code: 'heat_stress_risk',
  severity: 'high',
  message: 'Resulting day temperature crosses the bounded heat-stress threshold.',
  control: 'temperature_day',
};

function mockScenarioResponse(violatedConstraints: Record<string, unknown>[]) {
  fetchMock.mockImplementation(async (input: RequestInfo | URL) => {
    const url = String(input);
    if (!url.endsWith('/models/scenario')) throw new Error(`Unexpected request: ${url}`);
    return {
      ok: true,
      json: async () => ({
        status: 'success',
        crop: 'tomato',
        baseline_outputs: [{ horizon_hours: 336, yield_pred: 10.0 }],
        outputs: [{
          horizon_hours: 336,
          yield_pred: 11.0,
          energy_delta_vs_baseline: 1.0,
          source_sink_balance_delta: 0.1,
          constraint_violations: violatedConstraints,
        }],
        violated_constraints: violatedConstraints,
        confidence: 0.7,
      }),
    };
  });
}

async function runComparison(locale: 'ko' | 'en') {
  window.localStorage.setItem(LOCALE_STORAGE_KEY, locale);
  render(
    <LocaleProvider>
      <ModelScenarioWorkbench crop="Tomato" />
    </LocaleProvider>,
  );
  fireEvent.click(screen.getByRole('button', { name: locale === 'ko' ? '비교안 계산' : 'Compare candidate' }));
  await screen.findByText(locale === 'ko' ? '다음 단계' : 'Next step');
}

describe('ModelScenarioWorkbench constraint display', () => {
  beforeEach(() => {
    window.localStorage.clear();
    fetchMock.mockReset();
    vi.stubGlobal('fetch', fetchMock);
  });

  afterEach(() => {
    window.localStorage.clear();
    vi.unstubAllGlobals();
  });

  it('shows the backend constraint beside the candidate result and before the next step', async () => {
    mockScenarioResponse([HEAT_STRESS_VIOLATION]);
    await runComparison('en');

    const title = screen.getByText('Heat-stress risk');
    expect(screen.getByText('Crop and climate warnings')).toBeTruthy();
    expect(screen.getByText('High severity')).toBeTruthy();
    expect(screen.getByText('Day temperature may cross the crop stress threshold. Review cooling, ventilation, and shading margin.')).toBeTruthy();
    expect(screen.getByText('11.00')).toBeTruthy();
    const nextStep = screen.getByText('Next step');
    expect(title.compareDocumentPosition(nextStep) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('localizes the constraint title and severity in Korean', async () => {
    mockScenarioResponse([HEAT_STRESS_VIOLATION]);
    await runComparison('ko');

    expect(screen.getByText('재배 조건 경고')).toBeTruthy();
    expect(screen.getByText('고온 스트레스 위험')).toBeTruthy();
    expect(screen.getByText('심각도 높음')).toBeTruthy();
  });

  it('omits the constraint block when the candidate crosses no constraint', async () => {
    mockScenarioResponse([]);
    await runComparison('en');

    expect(screen.queryByText('Crop and climate warnings')).toBeNull();
    expect(screen.queryByText('Heat-stress risk')).toBeNull();
  });
});
