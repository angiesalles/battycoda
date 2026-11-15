/**
 * Upload Pre-Trained CNN Classifier Page Script
 *
 * Pre-populates available call short names when a target species is selected
 * or when an optional BattyCoda sidecar `.json` file is chosen.
 *
 * @module pages/upload-cnn-classifier
 */

function initUploadCnnClassifier() {
  const dataEl = document.getElementById('upload-cnn-data');
  const speciesSelect = document.getElementById('species_id');
  const classNamesInput = document.getElementById('class_names');
  const helperEl = document.getElementById('species-calls-helper');
  const sidecarInput = document.getElementById('sidecar_file');
  const sampleRateInput = document.getElementById('target_sample_rate');
  const normalizeCheckbox = document.getElementById('normalize_per_call');

  if (!dataEl || !speciesSelect || !classNamesInput) {
    return;
  }

  let speciesCallsMap = {};
  try {
    speciesCallsMap = JSON.parse(dataEl.dataset.speciesCalls || '{}');
  } catch (err) {
    console.warn('Could not parse species calls metadata:', err);
  }

  speciesSelect.addEventListener('change', () => {
    const calls = speciesCallsMap[speciesSelect.value] || [];
    if (calls.length > 0) {
      if (!classNamesInput.value.trim()) {
        classNamesInput.value = calls.join(', ');
      }
      if (helperEl) {
        helperEl.textContent = `Available call short names for this species (${calls.length}): ${calls.join(', ')}. Reorder or trim to match model outputs 0..C-1.`;
      }
    }
  });

  if (sidecarInput) {
    sidecarInput.addEventListener('change', () => {
      const file = sidecarInput.files && sidecarInput.files[0];
      if (!file) {
        return;
      }
      const reader = new FileReader();
      reader.onload = () => {
        try {
          const meta = JSON.parse(String(reader.result || '{}'));
          if (Array.isArray(meta.class_names) && meta.class_names.length > 0) {
            classNamesInput.value = meta.class_names.join(', ');
          }
          if (meta.target_sample_rate && sampleRateInput) {
            sampleRateInput.value = String(meta.target_sample_rate);
          }
          if (typeof meta.normalize_per_call === 'boolean' && normalizeCheckbox) {
            normalizeCheckbox.checked = meta.normalize_per_call;
          }
        } catch (err) {
          console.warn('Could not parse selected sidecar JSON:', err);
        }
      };
      reader.readAsText(file);
    });
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initUploadCnnClassifier);
} else {
  initUploadCnnClassifier();
}
