-- db.py створює нову версію довідника та запис аудиту в цій самій транзакції.
ALTER TABLE catalog_registry_audit DROP CONSTRAINT catalog_registry_audit_action_check;
ALTER TABLE catalog_registry_audit ADD CONSTRAINT catalog_registry_audit_action_check
    CHECK (action IN ('seed', 'draft', 'check', 'activate', 'rollback', 'taxonomy'));
