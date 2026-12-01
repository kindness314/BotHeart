package org.botheart.companion;

import java.security.KeyStoreException;
import java.security.ProviderException;
import javax.crypto.AEADBadTagException;
import org.junit.Test;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertNotEquals;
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

    @Test public void sameServerDraftsFollowTheAuthenticatedChatAcrossPairings() {
        var original = new ChatConnection("https://example.invalid", "first-token", "person-a");
        var rePaired = new ChatConnection("https://EXAMPLE.invalid:443", "rotated-token", "person-a");
        var otherPerson = new ChatConnection("https://example.invalid", "another-token", "person-b");
        var otherServer = new ChatConnection("https://example.invalid:8443", "another-token", "person-a");
        assertEquals(original.scope(), rePaired.scope());
        assertNotEquals(original.scope(), otherPerson.scope());
        assertNotEquals(original.scope(), otherServer.scope());
    }

    @Test public void aLegacyServerWithoutChatIdentityIsIsolatedByCredential() {
        var original = new ChatConnection("https://example.invalid", "first-token");
        var rotated = new ChatConnection("https://example.invalid", "rotated-token");
        var authenticated = new ChatConnection("https://example.invalid", "other-token", "first-token");
        assertNotEquals(original.scope(), rotated.scope());
        assertNotEquals(original.scope(), authenticated.scope());
    }
}
