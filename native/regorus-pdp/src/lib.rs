// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0

use std::num::{NonZeroU32, NonZeroU64};
use std::sync::OnceLock;
use std::time::{Duration, Instant};

use pyo3::exceptions::{PyRuntimeError, PyValueError};
use pyo3::prelude::*;
use regorus::utils::limits::{ExecutionTimerConfig, enforce_memory_limit, set_global_memory_limit};
use regorus::{Engine, Value};

const ALLOW: &str = "data.authz.allow";
const HAS_PERMISSIONS: &str = "data.authz.has_permissions";
const HAS_ROLE: &str = "data.authz.has_role";
static MEMORY_LIMIT: OnceLock<NonZeroU64> = OnceLock::new();

#[pyclass(frozen)]
struct PolicyProgram {
    engine: Engine,
}

#[pymethods]
impl PolicyProgram {
    #[new]
    fn new(py: Python<'_>, modules: Vec<(String, String)>) -> PyResult<Self> {
        py.detach(move || {
            let mut engine = Engine::new();
            engine.set_strict_builtin_errors(false);
            for (path, policy) in modules {
                engine
                    .add_policy(path, policy)
                    .map_err(|err| PyValueError::new_err(err.to_string()))?;
            }
            for entrypoint in [ALLOW, HAS_PERMISSIONS, HAS_ROLE] {
                engine
                    .eval_rule(entrypoint.to_owned())
                    .map_err(|err| PyValueError::new_err(err.to_string()))?;
            }
            Ok(Self { engine })
        })
    }

    fn runtime(
        &self,
        time_limit_ms: NonZeroU64,
        memory_limit_bytes: NonZeroU64,
    ) -> PyResult<PolicyRuntime> {
        let configured_limit = MEMORY_LIMIT.get_or_init(|| {
            set_global_memory_limit(Some(memory_limit_bytes.get()));
            memory_limit_bytes
        });
        if *configured_limit != memory_limit_bytes {
            return Err(PyValueError::new_err(
                "Regorus runtimes must share one process memory budget",
            ));
        }

        let mut engine = self.engine.clone();
        let time_limit = Duration::from_millis(time_limit_ms.get());
        engine.set_execution_timer_config(ExecutionTimerConfig {
            limit: time_limit,
            check_interval: NonZeroU32::MIN,
        });
        Ok(PolicyRuntime {
            engine,
            time_limit,
            memory_limit_bytes,
            has_data: false,
        })
    }
}

#[pyclass]
struct PolicyRuntime {
    engine: Engine,
    time_limit: Duration,
    memory_limit_bytes: NonZeroU64,
    has_data: bool,
}

impl PolicyRuntime {
    fn parse_json(&self, value: &str) -> PyResult<Value> {
        if value.len() as u64 > self.memory_limit_bytes.get() {
            return Err(PyValueError::new_err(
                "Policy JSON exceeds its input size limit",
            ));
        }
        Value::from_json_str(value).map_err(|err| PyValueError::new_err(err.to_string()))
    }

    fn evaluate(&mut self, py: Python<'_>, entrypoint: &str, input_json: &str) -> PyResult<String> {
        if !self.has_data {
            return Err(PyRuntimeError::new_err("Policy data is unavailable"));
        }

        py.detach(|| {
            let start = Instant::now();
            self.engine.set_input(self.parse_json(input_json)?);
            let result = self.engine.eval_rule(entrypoint.to_owned());
            self.engine.set_input(Value::Undefined);
            let result = result.map_err(|err| PyRuntimeError::new_err(err.to_string()))?;
            let json = if result == Value::Undefined {
                "null".to_owned()
            } else {
                result
                    .to_json_str()
                    .map_err(|err| PyRuntimeError::new_err(err.to_string()))?
            };
            enforce_memory_limit().map_err(|err| PyRuntimeError::new_err(err.to_string()))?;
            if start.elapsed() >= self.time_limit {
                return Err(PyRuntimeError::new_err(
                    "Policy evaluation exceeded its time limit",
                ));
            }
            Ok(json)
        })
    }
}

#[pymethods]
impl PolicyRuntime {
    fn set_data(&mut self, py: Python<'_>, data_json: &str) -> PyResult<()> {
        py.detach(|| {
            let data = self.parse_json(data_json)?;
            let mut candidate = self.engine.clone();
            candidate.clear_data();
            candidate
                .add_data(data)
                .map_err(|err| PyValueError::new_err(err.to_string()))?;
            candidate
                .compile_with_entrypoint(&ALLOW.into())
                .map_err(|err| PyValueError::new_err(err.to_string()))?;
            self.engine = candidate;
            self.has_data = true;
            Ok(())
        })
    }

    fn allow(&mut self, py: Python<'_>, input_json: &str) -> PyResult<String> {
        self.evaluate(py, ALLOW, input_json)
    }

    fn has_permissions(&mut self, py: Python<'_>, input_json: &str) -> PyResult<String> {
        self.evaluate(py, HAS_PERMISSIONS, input_json)
    }

    fn has_role(&mut self, py: Python<'_>, input_json: &str) -> PyResult<String> {
        self.evaluate(py, HAS_ROLE, input_json)
    }
}

#[pymodule]
fn helix_regorus_pdp(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<PolicyProgram>()?;
    module.add_class::<PolicyRuntime>()?;
    Ok(())
}
