package org.botheart.companion;

import java.security.KeyStoreException;
import java.security.ProviderException;
import javax.crypto.AEADBadTagException;
import org.junit.Test;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;

public final class CredentialFailureTest {
    @Test public void authenticatingBadStoredDataIsPermanent() {
        assertTrue(ChatConnection.isPermanent(new AEADBadTagException()));
        assertTrue(ChatConnection.isPermanent(new IllegalArgumentException()));
    }

    @Test public void aTemporaryKeystoreFailureLeavesTheCredentialAvailableForRetry() {
        assertFalse(ChatConnection.isPermanent(new KeyStoreException()));
        assertFalse(ChatConnection.isPermanent(new ProviderException()));
    }
}
