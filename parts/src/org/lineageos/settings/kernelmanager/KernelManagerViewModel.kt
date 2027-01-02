/*
 * Copyright (C) 2025 KamiKaonashi
 *           (C) 2026 zylhdrXP
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *      http://www.apache.org/licenses/LICENSE-2.0
 */

package org.lineageos.settings.kernelmanager

import android.app.Application
import android.content.Context
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import org.lineageos.settings.thermallimiter.ThermalLimiter

/** Per-cluster frequency selection and live telemetry held in the UI state. */
data class ClusterState(
    val policy: Int = 0,
    val label: String = "",
    val availableFreqs: List<String> = emptyList(),
    val maxFreq: String = "",
    val currentFreqKhz: Long? = null,
    val tempCelsius: Double? = null,
)

data class KernelState(
    val availableGovernors: List<String> = emptyList(),
    val activeGovernor: String = "",
    val currentGovernor: String = "",
    val clusters: List<ClusterState> = emptyList(),
    val applyOnBoot: Boolean = false,
    val cpuUsagePercent: Int? = null,
    val cpuTempCelsius: Double? = null,
    val peakFreqKhz: Long? = null,
)

private data class LoadedKernelState(
    val availableGovernors: List<String>,
    val activeGovernor: String,
    val currentGovernor: String,
    val clusters: List<ClusterState>,
)

class KernelManagerViewModel(application: Application) : AndroidViewModel(application) {
    private val prefs = application.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    private val _state = MutableStateFlow(KernelState())
    val state: StateFlow<KernelState> = _state.asStateFlow()

    private var discoveredClusters: List<KernelManagerUtils.Cluster> = emptyList()
    private var telemetryJob: Job? = null
    private var prevStatSample: KernelManagerUtils.CpuStatSample? = null
    private val stateMutex = Mutex()

    init {
        loadSettings()
    }

    fun loadSettings() {
        viewModelScope.launch {
            stateMutex.withLock {
                loadSettingsLocked()
            }
        }
    }

    private suspend fun loadSettingsLocked() {
        val existingClusters = _state.value.clusters
        val loaded = withContext(Dispatchers.IO) {
            val availGovs = KernelManagerUtils.getAvailableGovernors()
            val discovered = KernelManagerUtils.getClusters()
            discoveredClusters = discovered
            val onlineGovs = discovered
                .filter { KernelManagerUtils.isClusterOnline(it) }
                .map { KernelManagerUtils.getCurrentGovernor(it.policy) }
            val primaryGov = onlineGovs.firstOrNull() ?: KernelManagerUtils.DEFAULT_GOVERNOR
            val activeLabel = if (onlineGovs.distinct().size <= 1) {
                primaryGov
            } else {
                "$primaryGov (mixed)"
            }
            val loadedClusters = discovered.map { cluster ->
                val existing = existingClusters.firstOrNull { it.policy == cluster.policy }
                ClusterState(
                    policy = cluster.policy,
                    label = cluster.label,
                    availableFreqs = KernelManagerUtils.getAvailableFrequencies(cluster.policy) ?: emptyList(),
                    maxFreq = KernelManagerUtils.getCurrentMaxFrequency(cluster.policy),
                    currentFreqKhz = existing?.currentFreqKhz,
                    tempCelsius = existing?.tempCelsius,
                )
            }
            LoadedKernelState(availGovs, activeLabel, primaryGov, loadedClusters)
        }

        _state.update {
            it.copy(
                availableGovernors = loaded.availableGovernors,
                activeGovernor = loaded.activeGovernor,
                currentGovernor = loaded.currentGovernor,
                clusters = loaded.clusters,
                applyOnBoot = prefs.getBoolean(PREF_APPLY_ON_BOOT, false),
            )
        }
    }

    fun setTelemetryActive(active: Boolean) {
        if (!active) {
            telemetryJob?.cancel()
            telemetryJob = null
            prevStatSample = null
            return
        }
        if (telemetryJob?.isActive == true) return
        telemetryJob = viewModelScope.launch {
            // Take a short initial delta so CPU load populates right away, then poll at 2s.
            var firstPass = true
            while (isActive) {
                refreshTelemetry()
                delay(if (firstPass) 250L else TELEMETRY_INTERVAL_MS)
                firstPass = false
            }
        }
    }

    private suspend fun refreshTelemetry() {
        val snapshot = withContext(Dispatchers.IO) {
            val clusters = discoveredClusters.ifEmpty {
                KernelManagerUtils.getClusters().also { discoveredClusters = it }
            }
            val newSample = KernelManagerUtils.sampleCpuStats()
            val usage = newSample?.overallUsageSince(prevStatSample)
            prevStatSample = newSample

            val peakTemp = KernelManagerUtils.getPeakCpuTempCelsius()
            val clusterTelemetry = clusters.associate { cluster ->
                val freq = KernelManagerUtils.getClusterCurrentFreqKhz(cluster)
                val temp = KernelManagerUtils.getClusterTempCelsius(cluster)
                cluster.policy to (freq to temp)
            }
            val peakFreqKhz = clusterTelemetry.values.mapNotNull { it.first }.maxOrNull()
            Triple(usage, peakTemp, peakFreqKhz to clusterTelemetry)
        }

        val (usage, peakTemp, freqData) = snapshot
        val (peakFreqKhz, clusterTelemetry) = freqData
        _state.update { s ->
            s.copy(
                cpuUsagePercent = usage ?: s.cpuUsagePercent,
                cpuTempCelsius = peakTemp,
                peakFreqKhz = peakFreqKhz,
                clusters = s.clusters.map { cluster ->
                    val pair = clusterTelemetry[cluster.policy]
                    if (pair != null) {
                        cluster.copy(currentFreqKhz = pair.first, tempCelsius = pair.second)
                    } else {
                        cluster
                    }
                }
            )
        }
    }

    fun updateGovernor(gov: String) {
        _state.update { it.copy(currentGovernor = gov) }
    }

    fun updateClusterMaxFreq(policy: Int, freq: String) {
        _state.update { s ->
            s.copy(clusters = s.clusters.map {
                if (it.policy == policy) it.copy(maxFreq = freq) else it
            })
        }
    }

    fun setApplyOnBoot(enabled: Boolean) {
        _state.update { it.copy(applyOnBoot = enabled) }
        val s = state.value
        val editor = prefs.edit().putBoolean(PREF_APPLY_ON_BOOT, enabled)
        if (enabled && !prefs.contains(PREF_GOVERNOR) && s.activeGovernor.isNotEmpty()) {
            val seedGov = s.activeGovernor.substringBefore(" ")
            editor.putString(PREF_GOVERNOR, seedGov)
        }
        editor.apply()
        ThermalLimiter.refreshCeilings()
    }

    fun applySettings(onComplete: (Boolean) -> Unit = {}) {
        val s = state.value
        viewModelScope.launch {
            val applied = stateMutex.withLock {
                val ok = withContext(Dispatchers.IO) {
                    val govOk = KernelManagerUtils.setGovernor(s.currentGovernor)
                    val editor = prefs.edit()
                    if (govOk) {
                        editor.putString(PREF_GOVERNOR, s.currentGovernor)
                    }
                    var freqOk = true
                    for (cluster in s.clusters) {
                        if (!KernelManagerUtils.isClusterOnline(cluster.policy)) continue
                        if (KernelManagerUtils.setMaxFrequency(cluster.policy, cluster.maxFreq)) {
                            editor.putString(maxKey(cluster.policy), cluster.maxFreq)
                        } else {
                            freqOk = false
                        }
                    }
                    editor.commit()

                    ThermalLimiter.refreshCeilings()
                    govOk && freqOk
                }
                // Read back so the UI shows what the kernel accepted, not what was requested.
                loadSettingsLocked()
                ok
            }
            onComplete(applied)
        }
    }

    fun resetSettings(onComplete: (Boolean) -> Unit = {}) {
        viewModelScope.launch {
            val resetOk = stateMutex.withLock {
                val ok = withContext(Dispatchers.IO) {
                    val keepApplyOnBoot = prefs.getBoolean(PREF_APPLY_ON_BOOT, false)
                    prefs.edit().clear().putBoolean(PREF_APPLY_ON_BOOT, keepApplyOnBoot).commit()
                    val res = KernelManagerUtils.resetToDefaults()
                    ThermalLimiter.refreshCeilings()
                    res
                }
                loadSettingsLocked()
                ok
            }
            onComplete(resetOk)
        }
    }

    companion object {
        const val PREFS_NAME = "kernel_manager_settings"
        const val PREF_GOVERNOR = "governor"
        const val PREF_APPLY_ON_BOOT = "apply_on_boot"
        private const val TELEMETRY_INTERVAL_MS = 2000L

        fun maxKey(policy: Int) = "policy${policy}_max_freq"
    }
}