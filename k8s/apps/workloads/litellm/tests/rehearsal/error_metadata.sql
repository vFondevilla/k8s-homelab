-- Disposable experiment only. Keep the provider's free-form text out of
-- opted-out spend rows without dropping the status used to identify a 499.
SET ROLE litellm;

CREATE FUNCTION rehearsal_error_metadata() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (
        SELECT FROM "LiteLLM_VerificationToken"
        WHERE token = NEW.api_key AND metadata->'store_prompts_in_spend_logs' = 'false'::jsonb
    ) THEN
        NEW.metadata := NEW.metadata #- '{error_information,error_message}'
                                     #- '{error_information,traceback}';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER rehearsal_error_metadata BEFORE INSERT OR UPDATE ON "LiteLLM_SpendLogs"
    FOR EACH ROW WHEN (NEW.metadata ? 'error_information')
    EXECUTE FUNCTION rehearsal_error_metadata();
