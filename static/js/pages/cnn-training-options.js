/**
 * CNN Training Options Toggle Script
 *
 * Dynamically toggles the 1D-CNN configuration panel, scratch vs. fine-tune
 * inputs, and dataset scope / explicit split batch pickers on classifier
 * training forms without inline scripts.
 *
 * @module pages/cnn-training-options
 */

function syncCnnOptionsVisibility() {
  const algoSelect = document.getElementById('algorithm_type');
  const cnnPanel = document.getElementById('cnn-options-panel');
  if (!algoSelect || !cnnPanel) {
    return;
  }

  const isCnn = algoSelect.value === 'cnn';
  cnnPanel.hidden = !isCnn;

  const cnnModeSelect = document.getElementById('cnn_mode');
  const scratchGroup = document.getElementById('cnn-scratch-preset-group');
  const finetuneGroup = document.getElementById('cnn-finetune-group');
  const padQuantileGroup = document.getElementById('cnn-pad-quantile-group');
  const baseClassifierSelect = document.getElementById('base_classifier_id');

  if (cnnModeSelect && scratchGroup && finetuneGroup) {
    const isFinetune = isCnn && cnnModeSelect.value === 'finetune';
    scratchGroup.hidden = isFinetune;
    finetuneGroup.hidden = !isFinetune;
    if (padQuantileGroup) {
      padQuantileGroup.hidden = isFinetune;
    }
    if (baseClassifierSelect) {
      baseClassifierSelect.required = isFinetune;
    }
  }

  const splitModeSelect = document.getElementById('split_mode');
  const dataScopeGroup = document.getElementById('cnn-data-scope-group');
  const dataScopeSelect = document.getElementById('data_scope');
  const explicitBox = document.getElementById('cnn-explicit-split-box');
  const projectsBox = document.getElementById('cnn-selected-projects-box');
  const batchesBox = document.getElementById('cnn-selected-batches-box');

  if (splitModeSelect) {
    const isExplicit = isCnn && splitModeSelect.value === 'explicit_split';
    if (explicitBox) {
      explicitBox.hidden = !isExplicit;
    }
    if (dataScopeGroup) {
      dataScopeGroup.hidden = isExplicit;
    }

    const scopeVal = dataScopeSelect ? dataScopeSelect.value : 'all';
    if (projectsBox) {
      projectsBox.hidden = !isCnn || isExplicit || scopeVal !== 'selected_projects';
    }
    if (batchesBox) {
      batchesBox.hidden = !isCnn || isExplicit || scopeVal !== 'selected_batches';
    }
  }
}

function wireExclusiveExplicitBatchCheckboxes() {
  const trainCheckboxes = document.querySelectorAll('.cnn-train-batch-cb');
  const testCheckboxes = document.querySelectorAll('.cnn-test-batch-cb');

  trainCheckboxes.forEach((cb) => {
    cb.addEventListener('change', () => {
      if (cb.checked) {
        const matchingTest = document.getElementById(`test_batch_${cb.value}`);
        if (matchingTest) {
          matchingTest.checked = false;
        }
      }
    });
  });

  testCheckboxes.forEach((cb) => {
    cb.addEventListener('change', () => {
      if (cb.checked) {
        const matchingTrain = document.getElementById(`train_batch_${cb.value}`);
        if (matchingTrain) {
          matchingTrain.checked = false;
        }
      }
    });
  });
}

function initCnnTrainingOptions() {
  const idsToWatch = ['algorithm_type', 'cnn_mode', 'split_mode', 'data_scope'];
  idsToWatch.forEach((id) => {
    const el = document.getElementById(id);
    if (el) {
      el.addEventListener('change', syncCnnOptionsVisibility);
    }
  });

  wireExclusiveExplicitBatchCheckboxes();
  syncCnnOptionsVisibility();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', initCnnTrainingOptions);
} else {
  initCnnTrainingOptions();
}
