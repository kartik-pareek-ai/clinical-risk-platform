import type { Vitals } from '../types'

export const VITAL_FIELDS: {
  key: keyof Vitals
  label: string
  unit: string
  loinc: string
  normal: string
}[] = [
  { key: 'SPO2', label: 'SpO2', unit: '%', loinc: '59408-5 / 2708-6', normal: '≥ 95' },
  { key: 'SYSTOLIC_BP', label: 'Systolic BP', unit: 'mmHg', loinc: '8480-6', normal: '90–140' },
  { key: 'TEMPERATURE', label: 'Temperature', unit: '°C', loinc: '8310-5', normal: '36.1–37.8' },
  { key: 'WBC', label: 'WBC', unit: '×10⁹/L', loinc: '6690-2', normal: '4–11' },
]

export type Preset = {
  name: string
  hint: string
  values: Partial<Vitals>
}

export const PRESETS: Preset[] = [
  {
    name: 'Normal',
    hint: 'All vitals within reference range',
    values: { SPO2: 98, SYSTOLIC_BP: 122, TEMPERATURE: 36.9, WBC: 7.2 },
  },
  {
    name: 'Borderline',
    hint: 'Mild deterioration — monitor',
    values: { SPO2: 93, SYSTOLIC_BP: 98, TEMPERATURE: 38.0, WBC: 11.5 },
  },
  {
    name: 'High-risk sepsis',
    hint: 'Classic SIRS physiology',
    values: { SPO2: 88, SYSTOLIC_BP: 85, TEMPERATURE: 39.2, WBC: 18.0 },
  },
  {
    name: 'Missing vital',
    hint: 'Systolic BP and WBC absent → fallback priors',
    values: { SPO2: 97, TEMPERATURE: 37.1 },
  },
]
