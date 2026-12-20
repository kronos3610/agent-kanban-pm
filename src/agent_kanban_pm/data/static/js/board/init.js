    // --- Initialize ---
    initDragDrop();
    initWebSocket();
    initExpandedCards();
    loadReviewGateBadges();
    initBoardFilters();
    initNotificationSettings();
    fetchAgentApprovals();
    document.getElementById('approval-popup-overlay').dataset.cancelHandler = 'closeApprovalPopup';
    // Recover missed notifications even when a socket remains half-open.
    setInterval(function() { if (!document.hidden) fetchAgentApprovals(); }, 15000);
    document.addEventListener('visibilitychange', function() {
        if (!document.hidden) fetchAgentApprovals();
    });
