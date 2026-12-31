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

package org.lineageos.settings.gpumanager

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

class GpuManagerViewModel(application: Application) : AndroidViewModel(application) {

    private val gpuUtils = GpuManagerUtils()
    private val prefs = application.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
    private val stateMutex = Mutex()

    data class GpuState(
        val gpuModel: String = "",
        val currentMaxFreq: String = "",
        val availableFrequencies: List<String> = emptyList(),
        val currentFreq: String = "",
        val busyPercentage: String = "",
        val temperature: String = "",
        val thermalPowerLevel: String = "",
        val busSplit: Boolean = false,
        val applyOnBoot: Boolean = false
    )

    private data class GpuStaticInfo(
        val gpuModel: String,
        val currentMaxFreq: String,
        val availableFrequencies: List<String>,
        val busSplit: Boolean,
        val dynamic: GpuDynamicInfo,
    )

    private data class GpuDynamicInfo(
        val currentFreq: String,
        val busyPercentage: String,
        val temperature: String,
        val thermalPowerLevel: String,
    )

    private val _uiState = MutableStateFlow(GpuState())
    val uiState: StateFlow<GpuState> = _uiState.asStateFlow()
    private var telemetryJob: Job? = null

    init {
        viewModelScope.launch {
            stateMutex.withLock {
                loadInitialStateLocked()
            }
        }
    }

    private suspend fun loadInitialStateLocked() {
        val loaded = withContext(Dispatchers.IO) {
            GpuStaticInfo(
                gpuModel = gpuUtils.getGpuModel(),
                currentMaxFreq = gpuUtils.getCurrentMaxFrequency(),
                availableFrequencies = gpuUtils.getAvailableFrequencies()?.toList() ?: emptyList(),
                busSplit = gpuUtils.getBusSplit(),
                dynamic = readDynamicInfo(),
            )
        }
        _uiState.update {
            it.copy(
                gpuModel = loaded.gpuModel,
                currentMaxFreq = loaded.currentMaxFreq,
                availableFrequencies = loaded.availableFrequencies,
                currentFreq = loaded.dynamic.currentFreq,
                busyPercentage = loaded.dynamic.busyPercentage,
                temperature = loaded.dynamic.temperature,
                thermalPowerLevel = loaded.dynamic.thermalPowerLevel,
                busSplit = loaded.busSplit,
                applyOnBoot = prefs.getBoolean(PREF_APPLY_ON_BOOT, false),
            )
        }
    }

    private fun readDynamicInfo(): GpuDynamicInfo = GpuDynamicInfo(
        currentFreq = gpuUtils.getCurrentFrequency(),
        busyPercentage = gpuUtils.getGpuBusyPercentage(),
        temperature = gpuUtils.getGpuTemperature(),
        thermalPowerLevel = gpuUtils.getThermalPowerLevel(),
    )

    fun setTelemetryActive(active: Boolean) {
        if (!active) {
            telemetryJob?.cancel()
            telemetryJob = null
            return
        }
        if (telemetryJob?.isActive == true) return
        telemetryJob = viewModelScope.launch {
            while (isActive) {
                updateDynamicInfo()
                delay(2000)
            }
        }
    }

    private suspend fun updateDynamicInfo() {
        val dynamic = withContext(Dispatchers.IO) { readDynamicInfo() }
        _uiState.update {
            it.copy(
                currentFreq = dynamic.currentFreq,
                busyPercentage = dynamic.busyPercentage,
                temperature = dynamic.temperature,
                thermalPowerLevel = dynamic.thermalPowerLevel,
            )
        }
    }

    fun setMaxFrequency(freq: String) {
        _uiState.update { it.copy(currentMaxFreq = freq) }
    }

    fun setBusSplit(enabled: Boolean) {
        _uiState.update { it.copy(busSplit = enabled) }
    }

    fun setApplyOnBoot(enabled: Boolean) {
        _uiState.update { it.copy(applyOnBoot = enabled) }
        prefs.edit().putBoolean(PREF_APPLY_ON_BOOT, enabled).apply()
        ThermalLimiter.refreshCeilings()
    }

    fun applySettings() {
        val state = _uiState.value
        viewModelScope.launch {
            stateMutex.withLock {
                withContext(Dispatchers.IO) {
                    gpuUtils.setMaxFrequency(state.currentMaxFreq)
                    gpuUtils.setBusSplit(state.busSplit)

                    prefs.edit()
                        .putString(PREF_MAX_FREQ, state.currentMaxFreq)
                        .putBoolean(PREF_BUS_SPLIT, state.busSplit)
                        .apply()

                    ThermalLimiter.refreshCeilings()
                }
                // Read back so the UI shows what the kernel accepted, not what was requested.
                loadInitialStateLocked()
            }
        }
    }

    fun resetSettings() {
        viewModelScope.launch {
            stateMutex.withLock {
                withContext(Dispatchers.IO) {
                    val keepApplyOnBoot = prefs.getBoolean(PREF_APPLY_ON_BOOT, false)
                    prefs.edit().clear().putBoolean(PREF_APPLY_ON_BOOT, keepApplyOnBoot).apply()
                    gpuUtils.resetToDefaults()
                    ThermalLimiter.refreshCeilings()
                }
                loadInitialStateLocked()
            }
        }
    }

    companion object {
        const val PREFS_NAME = "gpu_manager_settings"
        const val PREF_MAX_FREQ = "max_freq"
        const val PREF_BUS_SPLIT = "bus_split"
        const val PREF_APPLY_ON_BOOT = "apply_on_boot"
    }
}