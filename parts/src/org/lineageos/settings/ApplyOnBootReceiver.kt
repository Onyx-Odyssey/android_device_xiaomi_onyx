package org.lineageos.settings

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.os.SystemProperties
import android.util.Log
import org.lineageos.settings.gpumanager.GpuManagerUtils
import org.lineageos.settings.gpumanager.GpuManagerViewModel
import org.lineageos.settings.kernelmanager.KernelManagerUtils
import org.lineageos.settings.kernelmanager.KernelManagerViewModel
import org.lineageos.settings.thermallimiter.ThermalLimiter
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

class ApplyOnBootReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent?) {
        val action = intent?.action ?: return
        if (action != Intent.ACTION_LOCKED_BOOT_COMPLETED && action != Intent.ACTION_BOOT_COMPLETED) {
            return
        }

        val appContext = context.applicationContext
        val pendingResult = goAsync()
        val finished = AtomicBoolean(false)
        val finishOnce = Runnable {
            if (finished.compareAndSet(false, true)) {
                pendingResult.finish()
            }
        }
        // Release goAsync before BroadcastReceiver's ANR window while keeping
        // the persistent process worker free to finish waiting for post-boot.
        mainHandler.postDelayed(finishOnce, GO_ASYNC_MAX_HOLD_MS)

        executor.execute {
            try {
                handleBootRestore(appContext, action)
            } finally {
                mainHandler.removeCallbacks(finishOnce)
                finishOnce.run()
            }
        }
    }

    private fun handleBootRestore(context: Context, action: String) {
        val kernelPrefs = context.getSharedPreferences(
            KernelManagerViewModel.PREFS_NAME, Context.MODE_PRIVATE
        )
        val gpuPrefs = context.getSharedPreferences(
            GpuManagerViewModel.PREFS_NAME, Context.MODE_PRIVATE
        )
        val kernelEnabled = kernelPrefs.getBoolean(KernelManagerViewModel.PREF_APPLY_ON_BOOT, false)
        val gpuEnabled = gpuPrefs.getBoolean(GpuManagerViewModel.PREF_APPLY_ON_BOOT, false)
        if (!kernelEnabled && !gpuEnabled) return

        // Avoid overwriting post-unlock user edits on BOOT_COMPLETED if LOCKED_BOOT_COMPLETED
        // already applied after QTI's post-boot tuning completed.
        if (action == Intent.ACTION_BOOT_COMPLETED && appliedAfterPostBoot.get()) {
            return
        }

        val postBootConfirmed = waitForPostBootTuning()

        if (kernelEnabled) {
            applyKernelSettings(context)
        }
        if (gpuEnabled) {
            applyGpuSettings(context)
        }
        ThermalLimiter.refreshCeilings()

        if (postBootConfirmed) {
            appliedAfterPostBoot.set(true)
        } else {
            // Defense in depth for builds without vendor.powerhal.init: re-check once after
            // QTI's kernel-post-boot script has had time to run past sys.boot_completed=1.
            SystemClock.sleep(FALLBACK_REVERIFY_DELAY_MS)
            if (kernelEnabled) {
                reapplyGovernorIfDrifted(context)
            }
            if (SystemProperties.get(PROP_SYS_BOOT_COMPLETED) == "1") {
                appliedAfterPostBoot.set(true)
            }
        }
    }

    /**
     * Waits until vendor.powerhal.init=1 (set right after kernel-post-boot finishes echoing
     * "walt" to scaling_governor), or falls back after sys.boot_completed=1 settles.
     */
    private fun waitForPostBootTuning(): Boolean {
        val deadline = SystemClock.elapsedRealtime() + POST_BOOT_WAIT_TIMEOUT_MS
        var bootCompletedAt = -1L

        while (SystemClock.elapsedRealtime() < deadline) {
            if (SystemProperties.get(PROP_POWERHAL_INIT) == "1") {
                return true
            }
            if (SystemProperties.get(PROP_SYS_BOOT_COMPLETED) == "1") {
                val now = SystemClock.elapsedRealtime()
                if (bootCompletedAt < 0L) {
                    bootCompletedAt = now
                } else if (now - bootCompletedAt >= FALLBACK_POST_BOOT_SETTLE_MS) {
                    return false
                }
            }
            SystemClock.sleep(POLL_INTERVAL_MS)
        }
        Log.w(TAG, "Timed out waiting for post-boot completion; applying settings anyway")
        return false
    }

    private fun applyKernelSettings(context: Context) {
        val prefs = context.getSharedPreferences(
            KernelManagerViewModel.PREFS_NAME, Context.MODE_PRIVATE
        )
        if (!prefs.getBoolean(KernelManagerViewModel.PREF_APPLY_ON_BOOT, false)) return

        val savedGov = prefs.getString(KernelManagerViewModel.PREF_GOVERNOR, null)
        if (!savedGov.isNullOrEmpty()) {
            val ok = KernelManagerUtils.setGovernor(savedGov)
            Log.i(TAG, "Applied boot governor '$savedGov': success=$ok")
        }

        // Restore every cluster that has a stored max. Clusters are discovered
        // at runtime so this covers onyx's four policies (0, 2, 5, 7).
        for (cluster in KernelManagerUtils.getClusters()) {
            prefs.getString(KernelManagerViewModel.maxKey(cluster.policy), null)
                ?.let { KernelManagerUtils.setMaxFrequency(cluster.policy, it) }
        }
    }

    private fun reapplyGovernorIfDrifted(context: Context) {
        val prefs = context.getSharedPreferences(
            KernelManagerViewModel.PREFS_NAME, Context.MODE_PRIVATE
        )
        if (!prefs.getBoolean(KernelManagerViewModel.PREF_APPLY_ON_BOOT, false)) return

        val savedGov = prefs.getString(KernelManagerViewModel.PREF_GOVERNOR, null) ?: return
        val clusters = KernelManagerUtils.getClusters()
        val drifted = clusters.any { cluster ->
            KernelManagerUtils.isClusterOnline(cluster) &&
                KernelManagerUtils.getCurrentGovernor(cluster.policy) != savedGov
        }
        if (drifted) {
            val ok = KernelManagerUtils.setGovernor(savedGov)
            Log.i(TAG, "Re-applied drifted boot governor '$savedGov': success=$ok")
        }
    }

    private fun applyGpuSettings(context: Context) {
        val prefs = context.getSharedPreferences(
            GpuManagerViewModel.PREFS_NAME, Context.MODE_PRIVATE
        )
        if (!prefs.getBoolean(GpuManagerViewModel.PREF_APPLY_ON_BOOT, false)) return

        val utils = GpuManagerUtils()
        prefs.getString(GpuManagerViewModel.PREF_MAX_FREQ, null)
            ?.let { utils.setMaxFrequency(it) }
        utils.setBusSplit(prefs.getBoolean(GpuManagerViewModel.PREF_BUS_SPLIT, true))
    }

    companion object {
        private const val TAG = "ApplyOnBootReceiver"
        private const val PROP_POWERHAL_INIT = "vendor.powerhal.init"
        private const val PROP_SYS_BOOT_COMPLETED = "sys.boot_completed"
        private const val POLL_INTERVAL_MS = 200L
        private const val POST_BOOT_WAIT_TIMEOUT_MS = 15_000L
        private const val FALLBACK_POST_BOOT_SETTLE_MS = 3_000L
        private const val FALLBACK_REVERIFY_DELAY_MS = 2_500L
        private const val GO_ASYNC_MAX_HOLD_MS = 7_500L

        private val appliedAfterPostBoot = AtomicBoolean(false)
        private val mainHandler = Handler(Looper.getMainLooper())
        private val executor = ThreadPoolExecutor(
            0, 1, 10L, TimeUnit.SECONDS,
            LinkedBlockingQueue(),
            { runnable -> Thread(runnable, "XiaomiPartsApplyBoot") }
        )
    }
}
