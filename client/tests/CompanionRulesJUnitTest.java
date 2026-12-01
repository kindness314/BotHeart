package org.botheart.companion;

import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

import org.junit.Test;

public final class CompanionRulesJUnitTest {
    @Test public void chatReceipts() { ChatReceiptTest.main(new String[0]); }
    @Test public void examFocus() { FocusRuleTest.main(new String[0]); }
    @Test public void localMonitoring() { LocalMonitorRulesTest.main(new String[0]); }

    @Test public void manualWindowValidation() {
        assertTrue(FocusRule.validManualWindow(2, 1));
        assertTrue(FocusRule.validManualWindow(1440, 1439));
        assertFalse(FocusRule.validManualWindow(1, 1));
        assertFalse(FocusRule.validManualWindow(1441, 1));
        assertFalse(FocusRule.validManualWindow(45, 0));
        assertFalse(FocusRule.validManualWindow(45, 45));
        assertFalse(FocusRule.validManualWindow(45, 46));
    }
}
